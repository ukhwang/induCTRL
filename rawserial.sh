#!/bin/sh
# USB 로 들어오는 글자 그대로 보기(10줄). 사용: sh rawserial.sh  또는  sh rawserial.sh 9600
cd "$(dirname "$0")/webapp/mic" && python3 -c "
import sys
from autoctl import StdlibSerial, TempReader
baud = int(sys.argv[1]) if len(sys.argv) > 1 else 115200
ports = TempReader.candidates()
print('USB 포트:', ports or '없음')
for p in ports:
    s = StdlibSerial(p, baud)
    print('---', p, baud, 'bps ---')
    for _ in range(10):
        line = s.readline(2.0)
        if line: print(line.decode('ascii', 'replace').rstrip())
    s.close()
" "$@"
