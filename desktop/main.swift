import Cocoa
import WebKit

// Monstar — native macOS wrapper.
// Hosts the local web UI inside a WKWebView, starts/stops the Python
// server itself, and opens external links in the user's default browser.

let kProjectDir = "/Users/dareomisore/Desktop/monstar"
let kServerPort = 8123
let kMainURL = URL(string: "http://127.0.0.1:\(kServerPort)/")!
let kPythonCandidates = [
    "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3",
    "/opt/homebrew/bin/python3",
    "/usr/local/bin/python3",
    "/usr/bin/python3",
]

func htmlEscape(_ s: String) -> String {
    s.replacingOccurrences(of: "&", with: "&amp;")
     .replacingOccurrences(of: "<", with: "&lt;")
     .replacingOccurrences(of: ">", with: "&gt;")
     .replacingOccurrences(of: "\"", with: "&quot;")
}

func placeholderHTML(title: String, subtitle: String, spinner: Bool) -> String {
    let spin = spinner ? "<div class=\"bar\"><i></i></div>" : ""
    return """
    <!doctype html><html><head><meta charset="utf-8"><style>
    :root{color-scheme:dark}
    html,body{height:100%;margin:0}
    body{background:#181817;color:#e8e8e6;font:14px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text",sans-serif;display:flex;align-items:center;justify-content:center;-webkit-font-smoothing:antialiased}
    .wrap{display:flex;flex-direction:column;align-items:center;gap:13px;text-align:center;max-width:440px;padding:24px}
    .logo{width:58px;height:58px;border-radius:17px;background:#232321;border:1px solid rgba(255,255,255,.08);display:flex;align-items:center;justify-content:center;font-size:29px;color:#4ca6ff}
    .title{font-size:17px;font-weight:600;color:#fff;letter-spacing:-0.01em}
    .sub{font-size:12.5px;color:rgba(255,255,255,.5);max-width:360px}
    .bar{width:150px;height:3px;border-radius:999px;background:#2a2a28;overflow:hidden;margin-top:4px}
    .bar i{display:block;width:40%;height:100%;background:#1a88ff;border-radius:999px;animation:slide 1.1s ease-in-out infinite}
    @keyframes slide{0%{transform:translateX(-110%)}100%{transform:translateX(360%)}}
    </style></head><body><div class="wrap">
    <div class="logo">◈</div>
    <div class="title">\(htmlEscape(title))</div>
    <div class="sub">\(htmlEscape(subtitle))</div>
    \(spin)
    </div></body></html>
    """
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKUIDelegate, WKNavigationDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    var serverProcess: Process?
    var logHandle: FileHandle?
    var startedServer = false
    var loadedMain = false
    var pollAttempts = 0

    // MARK: - Lifecycle

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        setupWindow()
        showPlaceholder(title: "Starting Monstar…", subtitle: "Bringing up your local workspace.", spinner: true)
        probeServer { [weak self] up in
            guard let self = self else { return }
            if up {
                self.loadMain()
            } else {
                self.startServer()
                self.pollAttempts = 0
                self.waitForServer()
            }
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag, let w = window {
            w.makeKeyAndOrderFront(nil)
        }
        return true
    }

    func applicationSupportsSecureRestorableState(_ app: NSApplication) -> Bool {
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        if startedServer, let p = serverProcess, p.isRunning {
            p.terminate()
            let deadline = Date().addingTimeInterval(1.5)
            while p.isRunning && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.03)
            }
            if p.isRunning {
                kill(p.processIdentifier, SIGKILL)
            }
        }
        serverProcess = nil
        try? logHandle?.close()
        logHandle = nil
    }

    // MARK: - Window + WebView

    func setupWindow() {
        let dark = NSColor(srgbRed: 0.094, green: 0.094, blue: 0.090, alpha: 1.0)
        let initial = NSRect(x: 0, y: 0, width: 1320, height: 880)
        let w = NSWindow(
            contentRect: initial,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        w.title = "Monstar"
        w.minSize = NSSize(width: 960, height: 640)
        w.isReleasedWhenClosed = false
        w.backgroundColor = dark
        w.delegate = self

        let restored = w.setFrameUsingName("MonstarMainWindow")
        w.setFrameAutosaveName("MonstarMainWindow")
        if !restored || !NSScreen.screens.contains(where: { $0.visibleFrame.intersects(w.frame) }) {
            w.center()
        }

        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        cfg.preferences.javaScriptCanOpenWindowsAutomatically = true
        if #available(macOS 11.0, *) {
            cfg.defaultWebpagePreferences.allowsContentJavaScript = true
        }

        let wv = WKWebView(frame: w.contentView?.bounds ?? NSRect(x: 0, y: 0, width: 1320, height: 880), configuration: cfg)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.uiDelegate = self
        wv.allowsBackForwardNavigationGestures = true
        if #available(macOS 12.0, *) {
            wv.underPageBackgroundColor = dark
        }
        if #available(macOS 13.3, *) {
            wv.isInspectable = true
        }

        w.contentView = wv
        self.window = w
        self.webView = wv
        w.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func showPlaceholder(title: String, subtitle: String, spinner: Bool) {
        webView.loadHTMLString(placeholderHTML(title: title, subtitle: subtitle, spinner: spinner), baseURL: nil)
    }

    func loadMain() {
        loadedMain = true
        var req = URLRequest(url: kMainURL, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 20)
        req.setValue("no-cache", forHTTPHeaderField: "Cache-Control")
        webView.load(req)
    }

    // MARK: - Server management

    func probeServer(_ done: @escaping (Bool) -> Void) {
        var req = URLRequest(url: kMainURL, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData, timeoutInterval: 0.7)
        req.httpMethod = "GET"
        let task = URLSession.shared.dataTask(with: req) { _, resp, _ in
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            DispatchQueue.main.async { done(ok) }
        }
        task.resume()
    }

    func startServer() {
        let dirURL = URL(fileURLWithPath: kProjectDir, isDirectory: true)
        // Log outside Desktop/Documents to avoid macOS privacy prompts blocking startup.
        let logsDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/Monstar", isDirectory: true)
        try? FileManager.default.createDirectory(at: logsDir, withIntermediateDirectories: true)
        let logURL = logsDir.appendingPathComponent("server.log")
        if !FileManager.default.fileExists(atPath: logURL.path) {
            FileManager.default.createFile(atPath: logURL.path, contents: nil)
        }
        // Open log handle off the main thread's critical path; never block UI.
        if let h = try? FileHandle(forWritingTo: logURL) {
            _ = try? h.seekToEnd()
            logHandle = h
        }

        guard let pythonBin = kPythonCandidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) }) else {
            showPlaceholder(title: "Python 3 was not found", subtitle: "Monstar needs Python 3.13 to run the server. Reinstall it and relaunch.", spinner: false)
            return
        }

        let p = Process()
        p.executableURL = URL(fileURLWithPath: pythonBin)
        p.arguments = ["-u", "server.py", "\(kServerPort)"]
        p.currentDirectoryURL = dirURL
        p.standardInput = FileHandle.nullDevice
        if let h = logHandle {
            p.standardOutput = h
            p.standardError = h
        } else {
            p.standardOutput = FileHandle.nullDevice
            p.standardError = FileHandle.nullDevice
        }
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" + (env["PATH"].map { ":" + $0 } ?? "")
        p.environment = env

        do {
            try p.run()
            serverProcess = p
            startedServer = true
        } catch {
            showPlaceholder(title: "Couldn't start the Monstar server", subtitle: error.localizedDescription, spinner: false)
        }
    }

    func waitForServer() {
        pollAttempts += 1
        if pollAttempts > 240 {
            let logPath = FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent("Library/Logs/Monstar/server.log").path
            showPlaceholder(
                title: "The Monstar server didn't start",
                subtitle: "Check \(logPath) for details, then press ⌘R to try again.",
                spinner: false
            )
            return
        }
        probeServer { [weak self] up in
            guard let self = self else { return }
            if up {
                self.loadMain()
            } else {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.12) {
                    self.waitForServer()
                }
            }
        }
    }

    // MARK: - Menus

    func buildMenu() {
        let main = NSMenu()

        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "About Monstar", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide Monstar", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthers = appMenu.addItem(withTitle: "Hide Others", action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(withTitle: "Show All", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit Monstar", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)

        let fileItem = NSMenuItem()
        let fileMenu = NSMenu(title: "File")
        let newSession = fileMenu.addItem(withTitle: "New Session", action: #selector(newSessionAction), keyEquivalent: "n")
        newSession.target = self
        fileMenu.addItem(.separator())
        let close = fileMenu.addItem(withTitle: "Close Window", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        close.target = nil
        fileItem.submenu = fileMenu
        main.addItem(fileItem)

        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        main.addItem(editItem)

        let viewItem = NSMenuItem()
        let viewMenu = NSMenu(title: "View")
        let reload = viewMenu.addItem(withTitle: "Reload", action: #selector(reloadPage), keyEquivalent: "r")
        reload.target = self
        viewMenu.addItem(.separator())
        let actual = viewMenu.addItem(withTitle: "Actual Size", action: #selector(resetZoom), keyEquivalent: "0")
        actual.target = self
        let zoomIn = viewMenu.addItem(withTitle: "Zoom In", action: #selector(zoomIn), keyEquivalent: "+")
        zoomIn.target = self
        let zoomOut = viewMenu.addItem(withTitle: "Zoom Out", action: #selector(zoomOut), keyEquivalent: "-")
        zoomOut.target = self
        viewMenu.addItem(.separator())
        let full = viewMenu.addItem(withTitle: "Enter Full Screen", action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        full.keyEquivalentModifierMask = [.command, .control]
        viewItem.submenu = viewMenu
        main.addItem(viewItem)

        let winItem = NSMenuItem()
        let winMenu = NSMenu(title: "Window")
        winMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        winMenu.addItem(.separator())
        winMenu.addItem(withTitle: "Bring All to Front", action: #selector(NSApplication.arrangeInFront(_:)), keyEquivalent: "")
        winItem.submenu = winMenu
        main.addItem(winItem)

        NSApp.mainMenu = main
        NSApp.windowsMenu = winMenu
    }

    @objc func newSessionAction() {
        guard loadedMain else { return }
        webView.evaluateJavaScript("(function(){var b=document.getElementById('newSessionBtn'); if(b) b.click();})()", completionHandler: nil)
    }

    @objc func reloadPage() {
        if loadedMain {
            webView.reload()
        } else {
            showPlaceholder(title: "Starting Monstar…", subtitle: "Bringing up your local workspace.", spinner: true)
            probeServer { [weak self] up in
                guard let self = self else { return }
                if up {
                    self.loadMain()
                } else {
                    self.startServer()
                    self.pollAttempts = 0
                    self.waitForServer()
                }
            }
        }
    }

    @objc func resetZoom() {
        webView.pageZoom = 1.0
    }

    @objc func zoomIn() {
        webView.pageZoom = min(2.0, webView.pageZoom + 0.1)
    }

    @objc func zoomOut() {
        webView.pageZoom = max(0.5, webView.pageZoom - 0.1)
    }

    // MARK: - Navigation

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = navigationAction.request.url, let frame = navigationAction.targetFrame, frame.isMainFrame {
            let isAbout = url.scheme == "about"
            let isLocalMain = (url.host == "127.0.0.1" || url.host == "localhost") && url.port == kServerPort
            if !isAbout && !isLocalMain {
                if url.scheme == "http" || url.scheme == "https" {
                    NSWorkspace.shared.open(url)
                }
                decisionHandler(.cancel)
                return
            }
        }
        decisionHandler(.allow)
    }

    // MARK: - WKUIDelegate

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url, let scheme = url.scheme?.lowercased(),
           scheme == "http" || scheme == "https" || scheme == "mailto" {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        alert.runModal()
        completionHandler()
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        completionHandler(alert.runModal() == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = prompt
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        let result = alert.runModal()
        completionHandler(result == .alertFirstButtonReturn ? field.stringValue : nil)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
