#!/bin/sh
# PyTorch 확인·설치 (AI 모드 학습용). 사용: sh torch.sh
#  - 이미 있으면 버전만 보여 줌
#  - 없으면 CPU 용 PyTorch 설치(인터넷 필요, 약 200MB, 몇 분). 설치 안 해도 AI 는 기본 로지스틱으로 동작
cd "$(dirname "$0")" || exit 1
if python3 -c "import torch" 2>/dev/null; then
  python3 -c "import torch; print('PyTorch 있음:', torch.__version__, '→ [학습하기] 누르면 PyTorch 로 학습')"
  exit 0
fi
echo "PyTorch 없음 → 설치합니다 (인터넷 연결 필요)"
if ! python3 -m pip --version >/dev/null 2>&1; then
  echo "pip 이 없어요. 먼저: sudo apt install -y python3-pip  (그 다음 sh torch.sh 다시)"
  exit 1
fi
python3 -m pip install --user torch --index-url https://download.pytorch.org/whl/cpu \
  || python3 -m pip install --user torch \
  || { echo "설치 실패 → 인터넷 확인. (설치 안 돼도 AI 는 기본 로지스틱으로 동작해요)"; exit 1; }
python3 -c "import torch; print('설치 완료:', torch.__version__, '→ sh start.sh 다시 켜고 [학습하기]')"
