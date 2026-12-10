"""배치 실행 루프 (mock / observe / live)."""
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, TextIO

from . import actuator as actuator_mod
from . import config as config_mod
from . import db as db_mod
from . import decode as decode_mod
from . import modbus_io
from . import sim as sim_mod
from .acquisition import PlanItem, SampleSource, acquire_cycle
from .actuator import MockActuator, NoWriteActuator, StopActuator, StopWriteResult
from .mock import SCENARIOS, MockPlant, MockSource, apply_mock_defaults
from .ml_judge import MlTopJudge, load_model
from .models import (ANALOG_CHANNELS, CH_ROTATION, CH_STOP_FEEDBACK, CH_TURBIDITY_TOP, EV_ERROR,
                     EV_ML_COMPLETE, EV_MODBUS_RESPONSE, EV_RUN_FINISHED, EV_RUN_STARTED,
                     EV_STOP_BLOCKED, EV_STOP_CONFIRMED, EV_STOP_REQUESTED, EV_STOP_UNCONFIRMED,
                     EV_WARNING, FS_ABORTED, FS_AUTO_STOP_CONFIRMED, FS_CANDIDATE_RECORDED,
                     FS_CANDIDATE_UNVERIFIED, FS_INTERRUPTED, FS_NO_CANDIDATE, FS_RUNNING,
                     FS_STOP_UNCONFIRMED, MATERIAL_CHANNELS, ST_OK, EventRecord)
from .processing import BatchProcessor, CycleResult
from .stopctl import CONFIRMED, StopMonitor
from .timeutil import ScaledClock, SimClock, real_clock, real_sleep, utc_now_iso

MOCK_DEFAULT_SAMPLES = 240


class LiveGateError(RuntimeError):
    def __init__(self, missing: List[str]) -> None:
        super().__init__("live 모드 시작 거부 — 빠진 조건:\n  - " + "\n  - ".join(missing))
        self.missing = missing


class BatchExistsError(RuntimeError):
    pass


@dataclass
class RunOptions:
    mode: str
    material: str
    batch_id: str
    start_trigger: str = "rpm"
    arm_stop: bool = False
    samples: int = 0
    scenario: str = "normal"
    fast: bool = False
    db_path: Optional[str] = None
    status_every: int = 10
    sim: Optional[sim_mod.SimParams] = None      # 실시간 시뮬레이터 조건(없으면 기존 동작)
    stop_grace_s: Optional[float] = None         # 정지 확인 후 수집을 마무리하는 유예시간


@dataclass
class RunSummary:
    batch_id: str
    final_status: str
    cycles: int
    candidate_t: Optional[float]
    stop_requested: bool
    events: List[str] = field(default_factory=list)
    mock_actuator: Optional[MockActuator] = None


def build_plan(cfg: Dict[str, Any], material: str, mode: str) -> List[PlanItem]:
    """읽기 순서: 회전 카운터 → 판정 채널 → 나머지 → 정지 피드백."""
    order = [CH_ROTATION] + list(MATERIAL_CHANNELS[material])
    order += [c for c in ANALOG_CHANNELS if c not in order]
    plan = []  # type: List[PlanItem]
    for name in order:
        ch = cfg["channels"][name]
        if mode == "mock":
            plan.append(PlanItem(name, ch, True))
            continue
        mapped = config_mod.channel_is_mapped(name, ch)
        reason = None
        if not mapped:
            missing = config_mod.missing_mapping_fields(name, ch)
            reason = "mapping_verified={} / null: {}".format(ch.get("mapping_verified"),
                                                             ", ".join(missing) or "-")
        plan.append(PlanItem(name, ch, mapped, False, reason))
    fb = cfg.get("stop_feedback")
    if mode != "mock" and isinstance(fb, dict) and fb.get("verified") is True and fb.get("address") is not None:
        plan.append(PlanItem(CH_STOP_FEEDBACK, fb, True, True))
    return plan


def _status_line(res: CycleResult, t_start: float) -> str:
    rpm = "-" if res.rpm is None else "{:.1f}".format(res.rpm)
    hold = "-" if res.decision.hold_s is None else "{:.1f}s".format(res.decision.hold_s)
    reasons = ",".join(res.decision.reasons[:4])
    return "[{:7.1f}s] seq={} rpm={} state={} hold={} {}".format(
        res.t_eval - t_start, res.seq, rpm, res.decision.state, hold, reasons)


class BatchRunner:
    def __init__(self, cfg: Dict[str, Any], opts: RunOptions,
                 clock: Optional[Callable[[], float]] = None,
                 sleep: Optional[Callable[[float], None]] = None,
                 out: Optional[TextIO] = None, err: Optional[TextIO] = None) -> None:
        self.opts = opts
        self.out = out if out is not None else sys.stdout
        self.err = err if err is not None else sys.stderr
        if opts.mode not in ("mock", "observe", "live"):
            raise ValueError("mode 는 mock/observe/live 중 하나")
        if opts.mode != "mock" and (opts.fast or opts.scenario != "normal"):
            raise ValueError("--fast / --scenario 는 mock 모드 전용입니다")

        errors = config_mod.validate_config(cfg)
        if errors:
            raise config_mod.ConfigError(errors)
        if opts.mode == "live":
            missing = config_mod.check_live_readiness(cfg, opts.material, opts.arm_stop)
            if missing:
                raise LiveGateError(missing)

        self.cfg = apply_mock_defaults(cfg) if opts.mode == "mock" else config_mod.deep_copy(cfg)
        if opts.mode == "mock":
            errors = config_mod.validate_config(self.cfg)
            if errors:
                raise config_mod.ConfigError(errors)
            if opts.scenario not in SCENARIOS:
                raise ValueError("알 수 없는 시나리오: {} (가능: {})".format(
                    opts.scenario, ", ".join(sorted(SCENARIOS))))

        if clock is None:
            if opts.mode == "mock" and opts.fast:
                sim_clock = SimClock()
                clock, sleep = sim_clock.now, sim_clock.sleep
            elif opts.mode == "mock" and opts.sim is not None and opts.sim.speed_factor != 1.0:
                scaled = ScaledClock(opts.sim.speed_factor)
                clock, sleep = scaled.now, scaled.sleep
            else:
                clock, sleep = real_clock, real_sleep
        self.clock = clock
        self.sleep = sleep if sleep is not None else real_sleep
        self.interval = float(self.cfg["decision"]["interval_seconds"])
        self.budget = float(self.cfg["cycle_budget_s"])
        self.samples = opts.samples
        if opts.mode == "mock" and self.samples == 0 and opts.fast:
            self.samples = MOCK_DEFAULT_SAMPLES
        self.db_path = opts.db_path or self.cfg["database"]

        # 자문 ML 판정(선택, 기본 꺼짐). 기록만 하고 규칙·정지 경로를 건드리지 않습니다.
        self.ml_judge = None  # type: Optional[MlTopJudge]
        self.ml_complete_emitted = False
        ml_block = self.cfg.get("ml_judge")
        if isinstance(ml_block, dict) and ml_block.get("enabled") is True:
            if ml_block.get("mode") != "advisory":
                raise config_mod.ConfigError(["ml_judge.mode 는 'advisory'만 허용합니다"])
            model_path = ml_block.get("model") or "ml_top_judge_v1.json"
            try:
                model = load_model(model_path)
            except (ValueError, OSError) as exc:
                raise config_mod.ConfigError(
                    ["ml_judge 모델을 읽을 수 없습니다: {}".format(exc)])
            min_elapsed = ml_block.get("min_elapsed_s")
            confirm = ml_block.get("confirm_cycles")
            self.ml_judge = MlTopJudge(
                model,
                window_s=float(self.cfg["decision"]["window_seconds"]),
                interval_s=self.interval,
                min_elapsed_s=(float(min_elapsed) if min_elapsed is not None
                               else float(model.get("min_elapsed_s", 10.0))),
                confirm_cycles=(int(confirm) if confirm is not None
                                else int(model.get("confirm_cycles", 2))),
            )

        self.source = None  # type: Optional[SampleSource]
        self.actuator = None  # type: Optional[StopActuator]
        self.plant = None  # type: Optional[MockPlant]
        self.stop_monitor = None  # type: Optional[StopMonitor]
        self.stop_requested = False
        self.candidate_verified = None  # type: Optional[bool]
        self.event_log = []  # type: List[str]
        self.stopped_confirmed_t = None  # type: Optional[float]
        self.sim_stall_warned = False

    # ------------------------------------------------------------------ #
    def _build_io(self) -> None:
        cfg, opts = self.cfg, self.opts
        if opts.mode == "mock":
            # Modbus 클라이언트를 만들지 않습니다.
            self.plant = MockPlant(cfg, opts.material, SCENARIOS[opts.scenario], self.clock,
                                   sim=opts.sim)
            self.source = MockSource(self.plant, self.clock, self.sleep)
            sc = SCENARIOS[opts.scenario]
            self.actuator = MockActuator(self.clock, sc.actuator_outcome, self.plant.stop, sc.motor_stops)
            return
        raw_client = modbus_io.create_tcp_client(cfg["host"], int(cfg["port"]), float(cfg["read_timeout_s"]))
        read_client = modbus_io.ReadOnlyModbusClient(raw_client)
        self.source = modbus_io.ModbusSource(read_client, int(cfg["unit_id"]))
        if opts.mode == "observe":
            self.actuator = NoWriteActuator()
        else:
            self.actuator = actuator_mod.ModbusStopActuator(cfg, self.clock)

    def _make_stop_monitor(self) -> Optional[StopMonitor]:
        act = self.cfg["actuator"]
        if any(act.get(k) is None for k in ("stopped_rpm_max", "stop_hold_seconds", "stop_confirm_timeout_s")):
            return None
        fb = self.cfg.get("stop_feedback")
        fb_on = (self.opts.mode != "mock" and isinstance(fb, dict) and fb.get("verified") is True
                 and fb.get("address") is not None)
        return StopMonitor(act["stopped_rpm_max"], act["stop_hold_seconds"], act["stop_confirm_timeout_s"],
                           fb_on, fb.get("stopped_value") if fb_on else None)

    def _event(self, con: Any, ev: EventRecord, t_start: float) -> None:
        db_mod.insert_event(con, self.opts.batch_id, ev, utc_now_iso(), t_start)
        self.event_log.append(ev.event_type)
        if ev.event_type not in ("hold_reset", "overrun"):
            print("  [event] {} @ {:.3f}s {}".format(ev.event_type, ev.monotonic_s - t_start,
                                                     _short(ev.detail)), file=self.out, flush=True)
        if ev.event_type in (EV_STOP_UNCONFIRMED,):
            print("경고: 정지 미확인 — {}. 운영자가 즉시 확인·수동 정지하세요.".format(
                ev.detail.get("reason")), file=self.err, flush=True)

    # ------------------------------------------------------------------ #
    def run(self) -> RunSummary:
        opts = self.opts
        con = db_mod.connect(self.db_path)
        if db_mod.batch_exists(con, opts.batch_id):
            con.close()
            raise BatchExistsError("batch_id '{}' 가 이미 있습니다. 새 batch_id 를 쓰세요.".format(opts.batch_id))
        cfg_json = config_mod.canonical_json(self.cfg)
        db_mod.create_batch(con, opts.batch_id, opts.material, opts.mode, opts.start_trigger,
                            opts.scenario if opts.mode == "mock" else None, utc_now_iso(),
                            cfg_json, config_mod.config_hash(self.cfg), FS_RUNNING)
        if opts.sim is not None:
            db_mod.insert_sim_run(con, opts.batch_id, opts.material, opts.sim,
                                  opts.sim.njs_rpm,
                                  sim_mod.fixed_baseline_energy_wh(opts.sim), utc_now_iso())
            con.commit()
        final_status = FS_RUNNING
        seq = 0
        processor = None  # type: Optional[BatchProcessor]
        t_start = self.clock()
        try:
            self._build_io()
            self.stop_monitor = self._make_stop_monitor()
            plan = build_plan(self.cfg, opts.material, opts.mode)
            t_start = self.clock()
            self._event(con, EventRecord(EV_RUN_STARTED, t_start, {
                "mode": opts.mode, "material": opts.material, "start_trigger": opts.start_trigger,
                "arm_stop": opts.arm_stop, "scenario": opts.scenario if opts.mode == "mock" else None,
                "fast": opts.fast, "unverified": config_mod.unverified_reasons(self.cfg, opts.material),
            }), t_start)
            dec_cfg = self.cfg["decision"]
            skip = set(dec_cfg.get("ignore_channels") or ())
            if dec_cfg.get("running_signal") == "pwm":
                skip.add(CH_ROTATION)          # RPM 센서 대신 모터 명령을 가동 신호로 씀
            for item in plan:
                if item.channel in skip:
                    continue
                if not item.mapped and item.channel in config_mod.required_channels(opts.material):
                    self._event(con, EventRecord(EV_WARNING, t_start, {
                        "channel": item.channel, "message": "판정에 필요한 채널이 UNMAPPED — 판정하지 않음",
                        "reason": item.unmapped_reason}), t_start)
            con.commit()
            processor = BatchProcessor(self.cfg, opts.material, opts.start_trigger, t_start)
            assert self.source is not None
            while self.samples == 0 or seq < self.samples:
                cycle_start = self.clock()
                raws, overrun = acquire_cycle(self.source, plan, self.clock, utc_now_iso,
                                              cycle_start, self.budget)
                res = processor.process(seq, raws)
                db_mod.insert_readings(con, opts.batch_id, seq, res.readings, t_start)
                d = res.decision
                db_mod.insert_decision(con, opts.batch_id, seq, res.t_eval, t_start, d.state, res.rpm,
                                       d.hold_s, d.verified, d.reasons)
                self._ml_observe(con, res, t_start)
                self._adam_temp(con, seq, res.t_eval, t_start)
                if overrun is not None:
                    self._event(con, overrun, t_start)
                for ev in res.events:
                    self._event(con, ev, t_start)
                if res.candidate_event is not None:
                    self.candidate_verified = bool(res.candidate_event.detail.get("verified"))
                    con.commit()
                    self._handle_candidate(con, res, t_start)
                if self.stop_monitor is not None and self.stop_requested:
                    for ev in self.stop_monitor.update(res.t_eval, res.rpm, res.feedback_value):
                        self._event(con, ev, t_start)
                        if ev.event_type == EV_STOP_CONFIRMED and self.stopped_confirmed_t is None:
                            self.stopped_confirmed_t = res.t_eval
                if self.plant is not None and self.plant.physics is not None:
                    sim_metric = self.plant.metrics(res.t_eval)
                    if sim_metric is not None:
                        db_mod.insert_sim_metric(con, opts.batch_id, seq, sim_metric)
                    physics = self.plant.physics
                    if physics.stalled and not self.sim_stall_warned:
                        self.sim_stall_warned = True
                        self._event(con, EventRecord(EV_WARNING, res.t_eval, {
                            "channel": "sim",
                            "message": "투입 부하 대비 회전수가 부족해 침전물이 뜨지 않습니다(Njs≈{:.0f} RPM)".format(
                                physics.params.njs_rpm),
                            "reason": "below_suspension_speed"}), t_start)
                con.commit()
                if opts.status_every and seq % opts.status_every == 0:
                    print(_status_line(res, t_start), file=self.out, flush=True)
                seq += 1
                if self.samples and seq >= self.samples:
                    break
                if (self.stopped_confirmed_t is not None and opts.stop_grace_s is not None
                        and self.clock() - self.stopped_confirmed_t >= opts.stop_grace_s):
                    break
                remaining = self.interval - (self.clock() - cycle_start)
                if remaining > 0:
                    self.sleep(remaining)
            final_status = self._final_status(interrupted=False)
        except KeyboardInterrupt:
            final_status = self._final_status(interrupted=True)
            raise
        except Exception as exc:
            final_status = FS_ABORTED
            try:
                self._event(con, EventRecord(EV_ERROR, self.clock(), {
                    "error": "{}: {}".format(type(exc).__name__, exc)}), t_start)
            except Exception:
                pass
            raise
        finally:
            # 종료 처리: 소켓만 닫습니다. DO 해제 쓰기는 하지 않습니다.
            try:
                self._event(con, EventRecord(EV_RUN_FINISHED, self.clock(), {
                    "final_status": final_status, "cycles": seq}), t_start)
                db_mod.finish_batch(con, opts.batch_id, final_status, utc_now_iso())
            finally:
                if self.source is not None:
                    self.source.close()
                if self.actuator is not None:
                    self.actuator.close()
                con.close()
        cand_t = processor.decision.candidate_t if processor is not None else None
        return RunSummary(opts.batch_id, final_status, seq, cand_t, self.stop_requested,
                          list(self.event_log),
                          self.actuator if isinstance(self.actuator, MockActuator) else None)

    def _adam_temp(self, con: Any, seq: int, t_now: float, t_start: float) -> None:
        """선택: ESP32 온도가 ADAM 을 거쳐 들어올 때(temperature.source="adam") 같은 연결로 읽습니다."""
        tcfg = self.cfg.get("temperature")
        if self.opts.mode == "mock" or not isinstance(tcfg, dict) or tcfg.get("source") != "adam":
            return
        if tcfg.get("address_zero_based") is None or self.source is None:
            return
        last = getattr(self, "_temp_last_t", None)
        if last is not None and t_now - last < float(tcfg.get("every_seconds", 2.0)):
            return
        self._temp_last_t = t_now
        ch = {"address_zero_based": int(tcfg["address_zero_based"]),
              "register_type": tcfg.get("register_type") or "holding",
              "data_type": tcfg.get("data_type") or "float32"}
        try:
            regs = self.source.read_channel("temp_c", ch)
            raw = decode_mod.decode_registers(regs, ch["data_type"], tcfg.get("word_order") or "big")
            value = decode_mod.to_engineering(raw, float(tcfg.get("scale", 1.0)), float(tcfg.get("offset", 0.0)))
            status, err = "OK", None
        except Exception as error:  # 온도는 판정에 안 쓰므로 실패해도 계속
            value, regs, status, err = None, [], "READ_ERROR", str(error)[:200]
        import json as _json
        con.execute(
            "INSERT INTO readings (batch_id, seq, channel, collected_at_utc, monotonic_s, elapsed_s, "
            "raw_json, value, unit, status, error_detail) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (self.opts.batch_id, seq, "temp_c", utc_now_iso(), t_now, round(t_now - t_start, 6),
             _json.dumps(list(regs)), value, "°C", status, err))

    def _ml_observe(self, con: Any, res: CycleResult, t_start: float) -> None:
        """자문 ML 판정: 상단 탁도를 한 주기씩 넣고 결과를 ml_judgments에 기록합니다.

        규칙 판정·후보·정지 경로를 건드리지 않습니다. ML이 완료라고 해도 정지하지 않고,
        최종 상태(final_status)도 바꾸지 않습니다. ML에 오류가 나면 조용히 끄고
        규칙만 계속합니다.
        """
        if self.ml_judge is None:
            return
        top = None
        for r in res.readings:
            if r.channel == CH_TURBIDITY_TOP and r.status == ST_OK and r.value is not None:
                top = r.value
                break
        if top is None:
            return
        try:
            out = self.ml_judge.observe(round(res.t_eval - t_start, 6), top)
        except Exception:
            self.ml_judge = None
            return
        if out is None:
            return
        db_mod.insert_ml_judgment(con, self.opts.batch_id, res.seq, res.t_eval, t_start, out)
        if out["complete"] and not self.ml_complete_emitted:
            self.ml_complete_emitted = True
            self._event(con, EventRecord(EV_ML_COMPLETE, res.t_eval, {
                "probability": out["probability"], "confidence": out["confidence"],
                "reason": out["reason"],
                "note": "자문 판정 — 규칙 판정과 별개로 기록만 합니다"}), t_start)

    # ------------------------------------------------------------------ #
    def _handle_candidate(self, con: Any, res: CycleResult, t_start: float) -> None:
        opts = self.opts
        if self.stop_requested:
            return
        verified = bool(res.candidate_event.detail.get("verified")) if res.candidate_event else False
        if opts.sim is not None and opts.sim.control_mode == "fixed":
            self._event(con, EventRecord(EV_STOP_BLOCKED, res.t_eval, {
                "reason": "fixed 기준 운전 — 자동 정지 없음(비교 기준값)"}), t_start)
            return
        if opts.mode == "observe":
            print("  observe 모드: 후보 시각만 기록 (쓰기 0회)", file=self.out, flush=True)
            return
        if opts.mode == "live" and not (verified and opts.arm_stop):
            self._event(con, EventRecord(EV_STOP_BLOCKED, res.t_eval, {
                "reason": "미검증 판정 또는 --arm-stop 없음 — live 정지 안 함"}), t_start)
            return
        if self.stop_monitor is None:
            self._event(con, EventRecord(EV_STOP_BLOCKED, res.t_eval, {
                "reason": "actuator.stopped_rpm_max/stop_hold_seconds/stop_confirm_timeout_s 미설정"}), t_start)
            return
        assert self.actuator is not None
        self.stop_requested = True
        t_req = self.clock()
        self._event(con, EventRecord(EV_STOP_REQUESTED, t_req, {
            "mode": opts.mode, "actuator": self.actuator.kind,
            "address": self.cfg["actuator"].get("stop_coil_address"),
            "value": self.cfg["actuator"].get("stop_value"),
            "unit_id": self.cfg.get("unit_id")}), t_start)
        con.commit()  # 쓰기 전에 요청 사실을 먼저 저장
        try:
            result = self.actuator.request_stop()
        except Exception as exc:  # 방어: 액추에이터 내부 예외도 '불명확'으로 처리
            result = StopWriteResult("error", "{}: {}".format(type(exc).__name__, exc), utc_now_iso(),
                                     self.clock(), 0)
        self._event(con, EventRecord(EV_MODBUS_RESPONSE, result.monotonic_s, result.as_detail()), t_start)
        for ev in self.stop_monitor.on_write_result(t_req, result.monotonic_s, result.outcome, result.detail):
            self._event(con, ev, t_start)
        con.commit()

    def _final_status(self, interrupted: bool) -> str:
        if self.stop_requested:
            if self.stop_monitor is not None and self.stop_monitor.state == CONFIRMED:
                return FS_AUTO_STOP_CONFIRMED
            return FS_STOP_UNCONFIRMED
        if self.candidate_verified is not None:
            return FS_CANDIDATE_RECORDED if self.candidate_verified else FS_CANDIDATE_UNVERIFIED
        return FS_INTERRUPTED if interrupted else FS_NO_CANDIDATE


def _short(detail: Dict[str, Any]) -> str:
    keys = ("trigger", "verified", "label", "since_t0_s", "outcome", "reason", "method", "old", "new",
            "skipped", "message", "final_status", "mode")
    parts = ["{}={}".format(k, detail[k]) for k in keys if k in detail]
    return " ".join(parts)


def run_batch(cfg: Dict[str, Any], opts: RunOptions, clock: Optional[Callable[[], float]] = None,
              sleep: Optional[Callable[[float], None]] = None, out: Optional[TextIO] = None,
              err: Optional[TextIO] = None) -> RunSummary:
    return BatchRunner(cfg, opts, clock, sleep, out, err).run()
