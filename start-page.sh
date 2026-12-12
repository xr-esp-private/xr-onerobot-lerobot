#!/usr/bin/env bash
# Open a terminal, run the teaching page in this window, then open the browser.
source "$HOME/h1_env.sh"
# 双击启动不是交互式 shell，bashrc 会直接返回，不会带上 Zenoh。
# 相机话题走 Zenoh，这里要显式加载，否则页面没有画面。
if [ -f /etc/zenoh/ros.env ]; then
  set -a
  # shellcheck disable=SC1091
  source /etc/zenoh/ros.env
  set +a
fi
cd "$HOME/xr-onerobot-lerobot"

url="http://127.0.0.1:8765/"
log="$HOME/xr-onerobot-lerobot/server.log"

listening() {
  python - "$url" << 'PY'
import sys
import urllib.request
try:
    urllib.request.urlopen(sys.argv[1], timeout=1)
except Exception:
    sys.exit(1)
PY
}

open_browser() {
  if command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$url" >/dev/null 2>&1 &
  else
    firefox "$url" >/dev/null 2>&1 &
  fi
}

echo "示教页面：$url"
echo

if listening; then
  echo "页面已经在运行。浏览器将打开上述地址。"
  echo "这个窗口接着显示已有日志。关闭它不会停止已经在跑的页面。"
  open_browser
  touch "$log"
  tail -n 80 -f "$log"
  exit 0
fi

echo "正在启动。日志显示在这个窗口里。关闭窗口或按 Ctrl+C 会停止页面。"
echo
(
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25; do
    if listening; then
      open_browser
      exit 0
    fi
    sleep 0.2
  done
  echo "页面没有在预期时间内打开。请看上面的日志。"
) &

python app.py
status=$?
echo
echo "页面已停止。"
read -r -p "按回车关闭此窗口。" _
exit "$status"
