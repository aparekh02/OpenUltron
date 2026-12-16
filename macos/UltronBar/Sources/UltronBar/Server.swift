import Foundation

/// Keeps the Ultron server running in the background while the menu-bar app is open.
///
/// Reads the repo's `.env` (OLLAMA_HOST etc.) the same way
/// `uv run --env-file .env ultron serve` would, starts
/// `.venv/bin/ultron serve` bound to 127.0.0.1 only, and restarts it if it dies.
/// A server that is already running (started by hand) is reused, not replaced.
final class Server {
    let repo: URL
    let port: Int
    private var child: Process?
    private var stopping = false
    private var launching = false
    private var watchdog: DispatchSourceTimer?
    private let logURL: URL

    init(repo: URL) {
        self.repo = repo
        let env = Server.loadDotEnv(repo.appendingPathComponent(".env"))
        port = Int(env["ULTRON_API_PORT"] ?? "") ?? 8000
        let dir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".openjarvis")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        logURL = dir.appendingPathComponent("macos-server.log")
    }

    var baseURL: URL { URL(string: "http://127.0.0.1:\(port)")! }
    var popupURL: URL { baseURL.appendingPathComponent("ultron/popup") }

    /// `KEY=value` lines; `#` comments and blank lines skipped, surrounding quotes removed.
    static func loadDotEnv(_ url: URL) -> [String: String] {
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { return [:] }
        var out: [String: String] = [:]
        for raw in text.split(whereSeparator: \.isNewline) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            guard !line.isEmpty, !line.hasPrefix("#"), let eq = line.firstIndex(of: "=") else { continue }
            var key = String(line[..<eq]).trimmingCharacters(in: .whitespaces)
            if key.hasPrefix("export ") { key = String(key.dropFirst(7)).trimmingCharacters(in: .whitespaces) }
            var val = String(line[line.index(after: eq)...]).trimmingCharacters(in: .whitespaces)
            if val.count >= 2, let f = val.first, let l = val.last, f == l, f == "\"" || f == "'" {
                val = String(val.dropFirst().dropLast())
            }
            if !key.isEmpty { out[key] = val }
        }
        return out
    }

    func healthy(timeout: TimeInterval = 1.5) -> Bool {
        var req = URLRequest(url: baseURL.appendingPathComponent("health"))
        req.timeoutInterval = timeout
        let sem = DispatchSemaphore(value: 0)
        var ok = false
        URLSession.shared.dataTask(with: req) { _, resp, _ in
            ok = (resp as? HTTPURLResponse)?.statusCode == 200
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + timeout + 0.5)
        return ok
    }

    func start() {
        stopping = false
        DispatchQueue.global(qos: .utility).async { [weak self] in self?.ensure() }
        if watchdog == nil {
            // Also covers a server we reused (started by hand or by an older
            // app instance): if it ever goes away, start our own.
            let t = DispatchSource.makeTimerSource(queue: .global(qos: .utility))
            t.schedule(deadline: .now() + 10, repeating: 5)
            t.setEventHandler { [weak self] in self?.ensure() }
            t.resume()
            watchdog = t
        }
    }

    private func ensure() {
        guard !stopping, !launching else { return }
        if let c = child, c.isRunning { return }
        if healthy() { return }  // someone already runs it: reuse
        launching = true
        defer { launching = false }
        launch()
    }

    private func launch() {
        let exe = repo.appendingPathComponent(".venv/bin/ultron")
        guard FileManager.default.isExecutableFile(atPath: exe.path) else {
            log("Missing \(exe.path). Run `uv sync ...` in the repo first.")
            return
        }
        let p = Process()
        p.executableURL = exe
        p.arguments = ["serve", "--host", "127.0.0.1", "--port", String(port)]
        p.currentDirectoryURL = repo
        var env = ProcessInfo.processInfo.environment
        // Apps launched from Finder get a minimal PATH; tools need Homebrew/node.
        let extra = ["/opt/homebrew/bin", "/usr/local/bin", repo.appendingPathComponent(".venv/bin").path,
                     FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".npm-global/bin").path]
        env["PATH"] = (extra + [env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"]).joined(separator: ":")
        for (k, v) in Server.loadDotEnv(repo.appendingPathComponent(".env")) where !v.isEmpty { env[k] = v }
        env["ULTRON_MAC_APP"] = "1"
        p.environment = env
        if !FileManager.default.fileExists(atPath: logURL.path) {
            FileManager.default.createFile(atPath: logURL.path, contents: nil)
        }
        if let fh = try? FileHandle(forWritingTo: logURL) {
            fh.seekToEndOfFile()
            p.standardOutput = fh
            p.standardError = fh
        }
        p.terminationHandler = { [weak self] proc in
            guard let self, !self.stopping else { return }
            self.log("Server exited (\(proc.terminationStatus)); the watchdog restarts it")
        }
        do {
            try p.run()
            child = p
            log("Started Ultron server pid \(p.processIdentifier) on 127.0.0.1:\(port)")
        } catch {
            log("Could not start server: \(error)")
        }
    }

    func stop() {
        stopping = true
        watchdog?.cancel()
        watchdog = nil
        guard let p = child, p.isRunning else { return }
        p.terminate()
        DispatchQueue.global().asyncAfter(deadline: .now() + 4) {
            if p.isRunning { kill(p.processIdentifier, SIGKILL) }
        }
        child = nil
    }

    func restart() {
        stop()
        DispatchQueue.global().asyncAfter(deadline: .now() + 1.5) { self.start() }
    }

    var logPath: String { logURL.path }

    private func log(_ s: String) {
        let line = "[UltronBar \(ISO8601DateFormatter().string(from: Date()))] \(s)\n"
        if let fh = try? FileHandle(forWritingTo: logURL) {
            fh.seekToEndOfFile()
            fh.write(line.data(using: .utf8)!)
            try? fh.close()
        }
    }
}
