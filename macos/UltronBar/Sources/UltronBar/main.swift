import AppKit
import ServiceManagement

/// Ultron for macOS: a menu-bar app (no Dock icon) that keeps the Ultron server
/// running and opens the quick-ask panel with a global hotkey (default ⌥Space).
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var status: NSStatusItem!
    private var server: Server!
    private var popup: PopupController!
    private var hotkey: Hotkey?
    private var hotkeyText = "option+space"

    func applicationDidFinishLaunching(_ note: Notification) {
        guard let repo = Self.repoURL() else {
            let a = NSAlert()
            a.messageText = "Ultron can't find the OpenUltron folder"
            a.informativeText = "Rebuild the app with macos/build.sh from inside the OpenUltron repo."
            a.runModal()
            NSApp.terminate(nil)
            return
        }
        let env = Server.loadDotEnv(repo.appendingPathComponent(".env"))
        hotkeyText = env["ULTRON_HOTKEY"].flatMap { $0.isEmpty ? nil : $0 } ?? "option+space"

        server = Server(repo: repo)
        server.start()
        popup = PopupController(server: server)
        registerHotkey()
        buildMenu()
    }

    func applicationWillTerminate(_ note: Notification) { server?.stop() }

    /// The repo path baked into Info.plist by build.sh (`UltronRepo`), or $ULTRON_REPO.
    static func repoURL() -> URL? {
        let candidates = [
            ProcessInfo.processInfo.environment["ULTRON_REPO"],
            Bundle.main.object(forInfoDictionaryKey: "UltronRepo") as? String,
        ].compactMap { $0 }
        for path in candidates {
            let url = URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
            if FileManager.default.fileExists(atPath: url.appendingPathComponent("pyproject.toml").path) { return url }
        }
        return nil
    }

    private func registerHotkey() {
        guard let (key, mods) = Hotkey.parse(hotkeyText) else {
            NSLog("Ultron: can't parse ULTRON_HOTKEY=%@", hotkeyText)
            return
        }
        hotkey = Hotkey(keyCode: key, modifiers: mods) { [weak self] in self?.popup.toggle() }
        if hotkey == nil {
            let a = NSAlert()
            a.messageText = "Another app already uses \(Self.pretty(hotkeyText))"
            a.informativeText = "Set ULTRON_HOTKEY in OpenUltron's .env (e.g. cmd+shift+u), then restart Ultron."
            a.runModal()
        }
    }

    static func pretty(_ s: String) -> String {
        s.lowercased().split(separator: "+").map { p -> String in
            switch p {
            case "cmd", "command": return "⌘"
            case "opt", "option", "alt": return "⌥"
            case "ctrl", "control": return "⌃"
            case "shift": return "⇧"
            case "space": return "Space"
            default: return p.uppercased()
            }
        }.joined()
    }

    // MARK: menu bar

    /// Menu-bar logo: a heavy, tightly set blue "ART" wordmark, drawn as vectors
    /// so it stays crisp at any scale.
    static func wordmark() -> NSImage {
        let text = "ART"
        let font = NSFont.systemFont(ofSize: 14, weight: .black)
        let attrs: [NSAttributedString.Key: Any] = [
            .font: font,
            .foregroundColor: NSColor(srgbRed: 0.16, green: 0.24, blue: 1.0, alpha: 1),
            .kern: -0.6,
        ]
        let str = NSAttributedString(string: text, attributes: attrs)
        let bounds = str.boundingRect(with: .zero, options: [.usesLineFragmentOrigin, .usesFontLeading])
        let size = NSSize(width: ceil(bounds.width) + 2, height: 18)
        let img = NSImage(size: size, flipped: false) { rect in
            // draw(at:) takes the line's bottom-left; the baseline sits |descender| above it.
            // Put the baseline so the capitals are centred vertically.
            let baseline = (rect.height - font.capHeight) / 2
            str.draw(at: NSPoint(x: 1, y: baseline + font.descender))
            return true
        }
        img.isTemplate = false
        img.accessibilityDescription = "Ultron"
        return img
    }

    private func buildMenu() {
        status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = status.button {
            button.image = Self.wordmark()
            button.setAccessibilityLabel("Ultron")
        }
        let menu = NSMenu()
        menu.addItem(item("Ask Ultron    \(Self.pretty(hotkeyText))", #selector(openPopup)))
        menu.addItem(item("Talk to Ultron", #selector(talk)))
        menu.addItem(.separator())
        let login = item("Start at Login", #selector(toggleLogin))
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        menu.addItem(login)
        menu.addItem(item("Restart Ultron Server", #selector(restartServer)))
        menu.addItem(item("Show Server Log", #selector(showLog)))
        menu.addItem(.separator())
        menu.addItem(item("Quit Ultron", #selector(quit), key: "q"))
        status.menu = menu
    }

    private func item(_ title: String, _ sel: Selector, key: String = "") -> NSMenuItem {
        let i = NSMenuItem(title: title, action: sel, keyEquivalent: key)
        i.target = self
        return i
    }

    @objc private func openPopup() { popup.show() }
    @objc private func talk() { popup.listen() }
    @objc private func restartServer() { server.restart(); popup.reload() }
    @objc private func showLog() { NSWorkspace.shared.open(URL(fileURLWithPath: server.logPath)) }
    @objc private func quit() { NSApp.terminate(nil) }

    @objc private func toggleLogin(_ sender: NSMenuItem) {
        do {
            if SMAppService.mainApp.status == .enabled {
                try SMAppService.mainApp.unregister()
            } else {
                try SMAppService.mainApp.register()
            }
        } catch {
            let a = NSAlert()
            a.messageText = "Couldn't change Start at Login"
            a.informativeText = error.localizedDescription
            a.runModal()
        }
        sender.state = SMAppService.mainApp.status == .enabled ? .on : .off
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
