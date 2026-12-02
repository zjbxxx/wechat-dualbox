import Cocoa
import WebKit

final class Shell: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var proc: Process?
    var spinner: NSProgressIndicator!
    var tip: NSTextField!
    var shuttingDown = false
    var restarts = 0
    var lastStartAt = Date()
    let urlFile = NSTemporaryDirectory() + "wdb-\(UUID().uuidString).url"

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        buildWindow()
        startServer()
    }

    func buildMenu() {
        let main = NSMenu()

        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 微信双开助手", action: nil, keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(withTitle: "隐藏其他", action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        appMenu.items.last?.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        main.addItem(editItem)
        let edit = NSMenu(title: "编辑")
        edit.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        edit.addItem(withTitle: "复制", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editItem.submenu = edit

        let winItem = NSMenuItem()
        main.addItem(winItem)
        let win = NSMenu(title: "窗口")
        win.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        win.addItem(withTitle: "关闭", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winItem.submenu = win

        NSApp.mainMenu = main
    }

    func buildWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1140, height: 790)
        window = NSWindow(contentRect: rect,
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "微信双开助手"
        window.titlebarAppearsTransparent = false
        window.minSize = NSSize(width: 940, height: 640)
        window.appearance = NSAppearance(named: .aqua)
        window.center()
        window.setFrameAutosaveName("WDBMainWindow")
        window.backgroundColor = NSColor(calibratedRed: 0.96, green: 0.96, blue: 0.97, alpha: 1)
        window.delegate = self

        let cfg = WKWebViewConfiguration()
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        web = WKWebView(frame: rect, configuration: cfg)
        web.autoresizingMask = [.width, .height]
        web.navigationDelegate = self
        web.setValue(false, forKey: "drawsBackground")
        window.contentView?.addSubview(web)

        spinner = NSProgressIndicator(frame: NSRect(x: rect.width / 2 - 12, y: rect.height / 2 - 4, width: 24, height: 24))
        spinner.style = .spinning
        spinner.controlSize = .small
        spinner.startAnimation(nil)
        spinner.autoresizingMask = [.minXMargin, .maxXMargin, .minYMargin, .maxYMargin]
        window.contentView?.addSubview(spinner)

        tip = NSTextField(labelWithString: "正在准备…")
        tip.font = NSFont.systemFont(ofSize: 12)
        tip.textColor = NSColor.secondaryLabelColor
        tip.alignment = .center
        tip.frame = NSRect(x: 0, y: rect.height / 2 - 40, width: rect.width, height: 18)
        tip.autoresizingMask = [.width, .minYMargin, .maxYMargin]
        window.contentView?.addSubview(tip)

        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func startServer() {
        guard let res = Bundle.main.resourceURL else { return showError("资源缺失", "找不到应用资源目录。") }
        let script = res.appendingPathComponent("server.py").path

        var py = "/usr/bin/python3"
        if !FileManager.default.isExecutableFile(atPath: py) { py = "/usr/bin/env" }

        let p = Process()
        if py == "/usr/bin/env" {
            p.executableURL = URL(fileURLWithPath: py)
            p.arguments = ["python3", script, "--url-file", urlFile]
        } else {
            p.executableURL = URL(fileURLWithPath: py)
            p.arguments = [script, "--url-file", urlFile]
        }
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try? FileManager.default.removeItem(atPath: urlFile)
        lastStartAt = Date()
        do { try p.run() } catch {
            return showError("启动失败", "无法运行本地服务：\(error.localizedDescription)")
        }
        proc = p

        p.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async {
                guard let self = self, !self.shuttingDown else { return }
                self.restarts += 1
                if self.restarts > 10 {
                    self.showError("本地服务反复退出",
                                   "服务已经连续异常退出多次，自动重试已停止。请退出应用后重新打开。")
                    return
                }
                self.spinner?.isHidden = false
                self.spinner?.startAnimation(nil)
                self.tip?.isHidden = false
                self.tip?.stringValue = "本地服务意外退出，正在自动重启…"
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { self.startServer() }
            }
        }

        DispatchQueue.global().async {
            var urlStr: String?
            for _ in 0..<200 {
                if let s = try? String(contentsOfFile: self.urlFile, encoding: .utf8), !s.isEmpty {
                    urlStr = s.trimmingCharacters(in: .whitespacesAndNewlines)
                    break
                }
                if !p.isRunning { break }
                Thread.sleep(forTimeInterval: 0.1)
            }
            try? FileManager.default.removeItem(atPath: self.urlFile)
            DispatchQueue.main.async {
                if let s = urlStr, let u = URL(string: s) {
                    self.tip.stringValue = "正在加载界面…"
                    self.web.load(URLRequest(url: u))
                } else {
                    self.showError("服务未启动", "本地服务没有在规定时间内启动。请确认系统已安装 Python 3（/usr/bin/python3）。")
                }
            }
        }
    }

    func showError(_ title: String, _ body: String) {
        spinner?.stopAnimation(nil)
        spinner?.isHidden = true
        tip?.stringValue = ""
        let html = """
        <html><body style="font-family:-apple-system,'PingFang SC';background:#f5f5f7;margin:0;
        display:flex;align-items:center;justify-content:center;height:100vh;color:#1d1d1f">
        <div style="text-align:center;max-width:420px">
        <div style="font-size:15px;font-weight:600;margin-bottom:8px">\(title)</div>
        <div style="font-size:12.5px;color:#6e6e76;line-height:1.7">\(body)</div>
        </div></body></html>
        """
        web.loadHTMLString(html, baseURL: nil)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        spinner?.stopAnimation(nil)
        spinner?.isHidden = true
        tip?.isHidden = true
        if Date().timeIntervalSince(lastStartAt) > 120 { restarts = 0 }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        showError("界面加载失败", error.localizedDescription)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        shuttingDown = true
        proc?.terminate()
    }
}

extension Shell: NSWindowDelegate {
    func windowWillClose(_ notification: Notification) {
        shuttingDown = true
        proc?.terminate()
        NSApp.terminate(nil)
    }
}

let app = NSApplication.shared
let shell = Shell()
app.delegate = shell
app.setActivationPolicy(.regular)
app.run()
