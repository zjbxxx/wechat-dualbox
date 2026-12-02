# 微信双开助手

一个 macOS 上的微信多开管理工具。给已安装的官方微信复制副本、修改 Bundle ID 重新签名，让多个微信账号在同一台 Mac 上同时在线，并提供一个可视化面板来管理这些副本。

> 本项目不包含、也不分发腾讯的任何二进制文件。它只操作你本机上已经安装好的微信。

## 它是怎么工作的

微信在 macOS 上是沙盒应用，同一个 Bundle ID 只能运行一个实例。多开的做法是：

1. 把 `/Applications/WeChat.app` 整包复制成 `/Applications/WeChat2.app`
2. 修改 `Info.plist` 里的 `CFBundleIdentifier` 为 `com.tencent.xinWeChat2` —— 沙盒容器路径随之变成 `~/Library/Containers/com.tencent.xinWeChat2`，登录态和聊天记录天然隔离
3. 用 `codesign --force --deep --sign -` 做 ad-hoc 重签（原签名已失效，不重签无法启动）

因为是两个不同的 Bundle ID，系统会把它们当成两个独立应用，各自有自己的容器、Dock 图标和窗口。

## 功能

- **创建副本**：自动挑选空闲编号（WeChat2、WeChat3……），复制、改 ID、重签、注册 Launch Services
- **独立图标**：内置 8 套彩色编号角标图标，和原版微信一眼区分；也支持导入自定义 icns/png
- **防覆盖加固**：`chflags uchg` 锁定 `Info.plist`、`MacOS`、`_CodeSignature`、`Sparkle.framework`，并关闭自动更新
- **健康检查**：识别副本是否被官方更新覆盖（Bundle ID 变回 `com.tencent.xinWeChat`）、签名是否失效、是否落后于原版版本
- **修复 / 刷新 / 删除**：一键重签、从原版重新提取源包、删除副本并清理容器
- **安全守卫**：所有删除操作只允许作用于 `/Applications/WeChat<数字>.app` 及其对应容器，拒绝任何其他路径

## 环境要求

- macOS 12 或更高
- Xcode Command Line Tools（`xcode-select --install`），提供 `swiftc` 和 `/usr/bin/python3`
- 已安装官方微信（`/Applications/WeChat.app`）

后端只使用 Python 标准库（兼容 3.9+），没有任何 pip 依赖。

## 构建

```bash
git clone <this-repo>
cd WeChatDualBox

./build.sh              # 构建到 ./dist/微信双开助手.app
./build.sh --install    # 构建并安装到 /Applications
./build.sh --clean      # 清理构建产物
```

脚本会编译 Swift 外壳、拷入后端与前端资源、校验 Python 语法、做 ad-hoc 签名并验证签名完整性。

## 使用

打开应用后，左侧是副本列表，右侧是详情。

1. 点「创建副本」生成 WeChat2
2. 在启动台或应用程序文件夹里打开 WeChat2，用第二个账号扫码登录
3. 想换图标就点「更换图标」，想重建就点「修复副本」

副本之间完全独立：聊天记录、登录态、缓存都不共享。删除副本时可以勾选是否连带删除聊天数据。

## 已知限制

- **通知可能不弹**：ad-hoc 签名的应用在某些 macOS 版本上拿不到通知授权（系统设置的通知列表里甚至不出现条目）。这一点尚未完全验证，如果你遇到，属于签名身份问题而非配置问题。
- **自动更新开关不一定持久**：Sparkle 的运行时偏好可能被微信在启动时重新写回。真正确保不被整包替换的办法，是在副本自己的「设置」里关掉自动更新；`uchg` 锁是第二道防线，它只能防就地改写，防不住目录级替换。
- **版本会分叉**：副本是被锁死的，原版会自动更新。原版升到新版本后，副本需要「刷新源包」重新提取才能跟上。
- **无沙盒运行**：ad-hoc 签名无法承载 `com.apple.security.app-sandbox` entitlement，副本以无沙盒方式运行，少量数据会落到 `~/Documents/app_data`。
- **未公证**：ad-hoc 签名在本机正常，拷贝到其他 Mac 会被 Gatekeeper 拦截，需要右键「打开」。
- 只在 Apple Silicon + macOS 15 上实测过。

## 免责声明

本项目仅供学习 macOS 应用签名、沙盒容器与 Bundle 机制使用。

- 修改客户端并多开违反微信用户协议，存在账号风险，请自行评估
- 请只用于自己拥有账号的设备与账号
- 使用本工具造成的任何后果（账号异常、数据丢失、系统问题）由使用者自行承担
- 与腾讯公司无关，未获其授权或认可

## 许可

MIT，见 [LICENSE](LICENSE)。
