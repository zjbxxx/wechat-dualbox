#!/bin/bash
# 微信双开助手 — 构建脚本
#
# 用法：
#   ./build.sh               构建到 ./dist/微信双开助手.app
#   ./build.sh --install     构建后安装到 /Applications（会先退出正在运行的助手）
#   ./build.sh --clean       只清理构建产物
#
# 依赖：Xcode Command Line Tools（提供 swiftc）、系统自带 python3

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_NAME="微信双开助手"
EXEC_NAME="WeChatDualBox"
BUILD_DIR="$ROOT/dist"
APP="$BUILD_DIR/$APP_NAME.app"

red()   { printf '\033[31m%s\033[0m\n' "$*"; }
green() { printf '\033[32m%s\033[0m\n' "$*"; }
info()  { printf '\033[36m==>\033[0m %s\n' "$*"; }
die()   { red "错误：$*"; exit 1; }

clean_only=0
do_install=0
for arg in "$@"; do
  case "$arg" in
    --install) do_install=1 ;;
    --clean)   clean_only=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) die "未知参数：$arg" ;;
  esac
done

if [ "$clean_only" = "1" ]; then
  rm -rf "$BUILD_DIR"
  green "已清理 $BUILD_DIR"
  exit 0
fi

# ---------- 环境检查 ----------
info "检查构建环境"
command -v xcrun >/dev/null 2>&1 || die "找不到 xcrun，请先安装 Xcode Command Line Tools：xcode-select --install"
# 优先用系统 python3：应用从 Finder 启动时 PATH 很干净，实际调用的就是 /usr/bin/python3
if [ -x /usr/bin/python3 ]; then
  PYTHON=/usr/bin/python3
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="$(command -v python3)"
else
  die "找不到 python3"
fi
SWIFTC="$(xcrun --find swiftc 2>/dev/null)" || die "找不到 swiftc，请执行 xcode-select --install"
SDK="$(xcrun --show-sdk-path)"
PYVER="$("$PYTHON" -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
echo "    swiftc : $SWIFTC"
echo "    SDK    : $SDK"
echo "    python : $PYVER  ($PYTHON)"

[ -f "$ROOT/server.py" ]        || die "缺少 server.py"
[ -f "$ROOT/shell/main.swift" ] || die "缺少 shell/main.swift"
[ -f "$ROOT/web/index.html" ]   || die "缺少 web/index.html"
[ -f "$ROOT/assets/Info.plist" ] || die "缺少 assets/Info.plist"

# ---------- 组装 app 包 ----------
info "准备目录"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

cp "$ROOT/assets/Info.plist" "$APP/Contents/Info.plist"
[ -f "$ROOT/assets/AppIcon.icns" ] && cp "$ROOT/assets/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"

# ---------- 编译外壳 ----------
info "编译外壳（Swift → Mach-O）"
"$SWIFTC" -O \
  -sdk "$SDK" \
  -target "$(uname -m)-apple-macosx12.0" \
  "$ROOT/shell/main.swift" \
  -o "$APP/Contents/MacOS/$EXEC_NAME" \
  -framework Cocoa -framework WebKit
chmod +x "$APP/Contents/MacOS/$EXEC_NAME"

# ---------- 拷入后端与前端资源 ----------
info "拷入 python 后端与前端"
cp "$ROOT/server.py" "$APP/Contents/Resources/server.py"
mkdir -p "$APP/Contents/Resources/web"
cp "$ROOT/web/index.html" "$APP/Contents/Resources/web/index.html"
if [ -d "$ROOT/icons" ]; then
  mkdir -p "$APP/Contents/Resources/icons"
  cp "$ROOT"/icons/*.png "$APP/Contents/Resources/icons/" 2>/dev/null || true
fi

# 校验后端语法，避免打包一个跑不起来的版本
"$PYTHON" -m py_compile "$APP/Contents/Resources/server.py" || die "server.py 语法错误"
rm -rf "$APP/Contents/Resources/__pycache__"

# ---------- 签名 ----------
info "ad-hoc 签名"
xattr -cr "$APP" 2>/dev/null || true
codesign --force --deep --sign - "$APP" >/dev/null 2>&1 || die "签名失败"
codesign --verify --deep --strict "$APP" || die "签名校验未通过"

SIZE="$(du -sh "$APP" | cut -f1)"
green "构建完成：${APP}（${SIZE}）"

# ---------- 安装 ----------
if [ "$do_install" = "1" ]; then
  TARGET="/Applications/$APP_NAME.app"
  info "安装到 $TARGET"
  osascript -e "quit app \"$APP_NAME\"" >/dev/null 2>&1 || true
  sleep 2
  pkill -f "$TARGET/Contents/MacOS/$EXEC_NAME" >/dev/null 2>&1 || true
  sleep 1
  rm -rf "$TARGET"
  cp -R "$APP" "$TARGET"
  xattr -cr "$TARGET" 2>/dev/null || true
  codesign --force --deep --sign - "$TARGET" >/dev/null 2>&1
  codesign --verify --deep --strict "$TARGET" || die "安装后签名校验失败"
  green "已安装：$TARGET"
  open "$TARGET"
else
  echo
  echo "直接运行：  open \"$APP\""
  echo "安装到应用程序：  $0 --install"
fi
