import AppKit
import WebKit

/// Borderless floating panel that can take keyboard focus (plain borderless
/// windows can't), shown above full-screen apps on every Space.
final class FloatingPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}

/// The ⌥Space quick-ask panel: a transparent web view that renders the
/// server's /ultron/popup page (an opaque retro arcade screen).
final class PopupController: NSObject, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate, NSWindowDelegate {
    private let panel: FloatingPanel
    private let web: WKWebView
    private let server: Server
    private var loaded = false
    private var retry: Timer?
    /// Panel size: resizable by dragging any edge; the last size is remembered.
    private static let sizeKey = "UltronPanelSize"
    private static let minSize = NSSize(width: 560, height: 400)
    private var size: NSSize = {
        if let s = UserDefaults.standard.string(forKey: PopupController.sizeKey) {
            let v = NSSizeFromString(s)
            if v.width >= PopupController.minSize.width && v.height >= PopupController.minSize.height { return v }
        }
        return NSSize(width: 860, height: 640)
    }()

    init(server: Server) {
        self.server = server
        panel = FloatingPanel(
            contentRect: NSRect(origin: .zero, size: size),
            styleMask: [.borderless, .nonactivatingPanel, .fullSizeContentView, .resizable],
            backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.minSize = PopupController.minSize
        panel.level = .statusBar
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]
        panel.isMovableByWindowBackground = true
        panel.hidesOnDeactivate = false
        panel.animationBehavior = .utilityWindow

        // Plain transparent host: the page draws its own opaque, pixel-cornered screen.
        let blur = NSView(frame: NSRect(origin: .zero, size: size))
        blur.wantsLayer = true
        blur.layer?.backgroundColor = NSColor.clear.cgColor
        blur.autoresizingMask = [.width, .height]

        let config = WKWebViewConfiguration()
        let ucc = WKUserContentController()
        config.userContentController = ucc
        config.mediaTypesRequiringUserActionForPlayback = []
        web = WKWebView(frame: blur.bounds, configuration: config)
        web.setValue(false, forKey: "drawsBackground")
        web.underPageBackgroundColor = .clear
        web.autoresizingMask = [.width, .height]
        web.allowsMagnification = false

        super.init()
        ucc.add(self, name: "ultron")
        web.navigationDelegate = self
        web.uiDelegate = self
        panel.delegate = self
        blur.addSubview(web)
        panel.contentView = blur
        loadStarting()
    }

    // MARK: show / hide

    var isVisible: Bool { panel.isVisible }

    /// Called when a reply or coding job finishes while the panel is closed.
    var onFinished: (() -> Void)?
    /// Called whenever the panel is shown (clears the finished marker).
    var onShown: (() -> Void)?

    func toggle() { isVisible ? hide() : show() }

    func show() {
        onShown?()
        if !loaded { load() }
        position()
        panel.alphaValue = 0
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.14
            panel.animator().alphaValue = 1
        }
        web.evaluateJavaScript("window.ultronShow && window.ultronShow()")
    }

    func hide() {
        guard panel.isVisible else { return }
        web.evaluateJavaScript("window.ultronHide && window.ultronHide()")
        NSAnimationContext.runAnimationGroup({ ctx in
            ctx.duration = 0.1
            panel.animator().alphaValue = 0
        }, completionHandler: { [weak self] in
            self?.panel.orderOut(nil)
            NSApp.hide(nil)  // give focus back to the app you were in
        })
    }

    /// Spotlight-like: horizontally centered, upper third of the screen with the mouse.
    private func position() {
        let mouse = NSEvent.mouseLocation
        let screen = NSScreen.screens.first { NSMouseInRect(mouse, $0.frame, false) } ?? NSScreen.main
        guard let vf = screen?.visibleFrame else { return }
        let w = min(size.width, vf.width - 40), h = min(size.height, vf.height - 40)
        let x = vf.midX - w / 2
        let y = vf.minY + vf.height * 0.58 - h / 2
        panel.setFrame(NSRect(x: x, y: max(vf.minY + 20, min(y, vf.maxY - h - 20)), width: w, height: h), display: true)
    }

    // Remember the size after the user drags an edge.
    func windowDidEndLiveResize(_ notification: Notification) {
        size = panel.frame.size
        UserDefaults.standard.set(NSStringFromSize(size), forKey: PopupController.sizeKey)
    }

    // Click anywhere else and the panel gets out of the way, like Spotlight.
    func windowDidResignKey(_ notification: Notification) { hide() }

    // MARK: loading

    private func loadStarting() {
        let html = """
        <html><body style="margin:0;height:100vh;display:grid;place-items:center;background:#07040f;
        color:#ff2bd6;font:bold 13px ui-monospace,Menlo;letter-spacing:.35em;box-shadow:inset 0 0 0 3px #3a2470">
        <div style="text-align:center"><div style="width:18px;height:18px;margin:0 auto 18px;background:#ff2bd6;
        box-shadow:24px 0 #19f6ff,-24px 0 #ffe94a;animation:p .9s steps(2) infinite"></div>INSERT COIN · STARTING</div>
        <style>@keyframes p{50%{opacity:0}}</style></body></html>
        """
        web.loadHTMLString(html, baseURL: nil)
    }

    func load() {
        retry?.invalidate()
        DispatchQueue.global().async { [weak self] in
            guard let self else { return }
            let ok = self.server.healthy()
            DispatchQueue.main.async {
                if ok {
                    self.web.load(URLRequest(url: self.server.popupURL))
                } else {
                    self.retry = Timer.scheduledTimer(withTimeInterval: 1.5, repeats: false) { [weak self] _ in self?.load() }
                }
            }
        }
    }

    func reload() { loaded = false; loadStarting(); load() }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if webView.url?.host == "127.0.0.1" {
            loaded = true
            if panel.isVisible { web.evaluateJavaScript("window.ultronShow && window.ultronShow()") }
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        loaded = false
        loadStarting()
        retry = Timer.scheduledTimer(withTimeInterval: 1.5, repeats: false) { [weak self] _ in self?.load() }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        self.webView(webView, didFailProvisionalNavigation: navigation, withError: error)
    }

    // Only Ultron's own local page may load inside the panel; links open in the browser.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        if url.scheme == "about" || (url.host == "127.0.0.1" && url.port == server.port) {
            decisionHandler(.allow)
        } else {
            if action.navigationType == .linkActivated { NSWorkspace.shared.open(url) }
            decisionHandler(.cancel)
        }
    }

    // Push-to-talk: grant the microphone to Ultron's own local page only.
    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        let ours = origin.host == "127.0.0.1" && origin.port == server.port && type == .microphone
        decisionHandler(ours ? .grant : .deny)
    }

    // MARK: messages from the page

    func userContentController(_ ucc: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.securityOrigin.host == "127.0.0.1",
              let body = message.body as? [String: Any], let type = body["type"] as? String else { return }
        switch type {
        case "hide": hide()
        case "done": if !isVisible { onFinished?() }
        case "open":
            if let path = body["path"] as? String { openProject(path, app: body["app"] as? String ?? "finder") }
        default: break
        }
    }

    /// Opens a coding job's folder. Only real folders inside the home directory.
    private func openProject(_ path: String, app: String) {
        let home = FileManager.default.homeDirectoryForCurrentUser.standardizedFileURL.resolvingSymlinksInPath().path
        let url = URL(fileURLWithPath: path).standardizedFileURL.resolvingSymlinksInPath()
        var isDir: ObjCBool = false
        guard url.path.hasPrefix(home + "/"), !url.path.contains("/."),
              FileManager.default.fileExists(atPath: url.path, isDirectory: &isDir), isDir.boolValue else { return }
        let ws = NSWorkspace.shared
        let cfg = NSWorkspace.OpenConfiguration()
        switch app {
        case "editor":
            let ids = ["com.todesktop.230313mzl4w4u92", "com.microsoft.VSCode", "dev.zed.Zed", "com.sublimetext.4"]
            if let appURL = ids.lazy.compactMap({ ws.urlForApplication(withBundleIdentifier: $0) }).first {
                ws.open([url], withApplicationAt: appURL, configuration: cfg)
            } else {
                ws.open(url)
            }
        case "run":  // a web project: open its page in the default browser
            let page = url.appendingPathComponent("index.html")
            if FileManager.default.fileExists(atPath: page.path) { ws.open(page) } else { ws.activateFileViewerSelecting([url]) }
        case "terminal":
            if let t = ws.urlForApplication(withBundleIdentifier: "com.apple.Terminal") {
                ws.open([url], withApplicationAt: t, configuration: cfg)
            }
        default:
            ws.activateFileViewerSelecting([url])
        }
        hide()
    }

    func listen() {
        if !isVisible { show() }
        web.evaluateJavaScript("window.ultronListen && window.ultronListen()")
    }
}
