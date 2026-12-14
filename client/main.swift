// me 工作台：一个原生窗口装本机服务的页面，外加程序坞角标、系统通知和服务没开时的重试。
// 界面在 core/webui，接口在 core/web.py；这里不放业务逻辑。
import Cocoa
import UserNotifications
import WebKit

let port = Bundle.main.object(forInfoDictionaryKey: "MePort") as? String ?? "8766"
let service = Bundle.main.object(forInfoDictionaryKey: "MeService") as? String ?? ""
let home = URL(string: "http://127.0.0.1:\(port)/")!
let debug = ProcessInfo.processInfo.environment["ME_DEBUG"] != nil   // 终端里带 ME_DEBUG=1 直接跑程序，看通知授权结果
let tabs = [("事情", "todos"), ("回话", "replies"), ("记忆", "memory"), ("技能", "cards")]

final class App: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate,
                 UNUserNotificationCenterDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var down: NSView!
    var loaded = false
    var canNotify = false     // 系统允许本程序发通知；允许了才让服务把提醒交过来
    var awake: NSObjectProtocol?

    func applicationDidFinishLaunching(_ n: Notification) {
        buildMenu()
        let bg = NSColor(name: nil) { $0.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(srgbRed: 15/255, green: 17/255, blue: 21/255, alpha: 1)
            : NSColor(srgbRed: 245/255, green: 246/255, blue: 248/255, alpha: 1) }
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1360, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "me"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.backgroundColor = bg
        window.minSize = NSSize(width: 420, height: 520)
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.center()
        window.setFrameAutosaveName("main")

        let cfg = WKWebViewConfiguration()
        cfg.applicationNameForUserAgent = "meClient"
        web = WKWebView(frame: .zero, configuration: cfg)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.underPageBackgroundColor = bg
        down = buildDown()
        let root = NSView()
        for v in [web!, down!] {
            v.translatesAutoresizingMaskIntoConstraints = false
            root.addSubview(v)
            NSLayoutConstraint.activate([
                v.leadingAnchor.constraint(equalTo: root.leadingAnchor), v.trailingAnchor.constraint(equalTo: root.trailingAnchor),
                v.topAnchor.constraint(equalTo: root.topAnchor), v.bottomAnchor.constraint(equalTo: root.bottomAnchor)])
        }
        down.isHidden = true
        window.contentView = root
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        web.load(URLRequest(url: home))

        let center = UNUserNotificationCenter.current()
        center.delegate = self
        center.requestAuthorization(options: [.alert, .sound, .badge]) { ok, err in
            if debug { NSLog("me 通知授权：%@ %@", ok ? "允许" : "不允许", err.map { "\($0)" } ?? "") }
            DispatchQueue.main.async { self.canNotify = ok }
        }
        // 窗口收起来也要按时去问状态，不然提醒会晚到，服务也会当工作台没开
        awake = ProcessInfo.processInfo.beginActivity(options: .userInitiatedAllowingIdleSystemSleep, reason: "按时取提醒")
        loadPeople()
        poll()
        Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in self?.poll() }
    }

    // MARK: 服务没开

    func buildDown() -> NSView {
        let label = NSTextField(labelWithString: "本机服务没开")
        label.font = .systemFont(ofSize: 17, weight: .semibold)
        let button = NSButton(title: "启动", target: self, action: #selector(startService))
        button.bezelStyle = .rounded
        button.keyEquivalent = "\r"
        button.setAccessibilityIdentifier("start-service")
        let box = NSStackView(views: [label, button])
        box.orientation = .vertical
        box.spacing = 14
        box.translatesAutoresizingMaskIntoConstraints = false
        let v = NSView()
        v.addSubview(box)
        NSLayoutConstraint.activate([box.centerXAnchor.constraint(equalTo: v.centerXAnchor),
                                     box.centerYAnchor.constraint(equalTo: v.centerYAnchor)])
        return v
    }

    @objc func startService() {
        guard !service.isEmpty else { return }
        let plist = NSHomeDirectory() + "/Library/LaunchAgents/\(service).plist"
        for args in [["bootstrap", "gui/\(getuid())", plist], ["kickstart", "gui/\(getuid())/\(service)"]] {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
            p.arguments = args
            try? p.run()
            p.waitUntilExit()
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { self.poll() }
    }

    func show(up: Bool) {
        down.isHidden = up
        web.isHidden = !up
        if up && !loaded { web.load(URLRequest(url: home)) }
    }

    func webView(_ w: WKWebView, didFinish n: WKNavigation!) { loaded = true }
    func webView(_ w: WKWebView, didFailProvisionalNavigation n: WKNavigation!, withError e: Error) { loaded = false; show(up: false) }
    func webViewWebContentProcessDidTerminate(_ w: WKWebView) { loaded = false; w.load(URLRequest(url: home)) }

    // MARK: 角标和通知

    func poll() {
        UNUserNotificationCenter.current().getNotificationSettings { s in
            DispatchQueue.main.async { self.canNotify = s.authorizationStatus == .authorized || s.authorizationStatus == .provisional }
        }
        var req = URLRequest(url: URL(string: "api/state" + (canNotify ? "?client=1" : ""), relativeTo: home)!)
        req.timeoutInterval = 4
        req.cachePolicy = .reloadIgnoringLocalCacheData
        URLSession.shared.dataTask(with: req) { data, _, err in
            let d = data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]
            DispatchQueue.main.async {
                guard let d = d else { if err != nil && !self.loaded { self.show(up: false) }; return }
                self.show(up: true)
                self.loadPeople()
                let c = d["counts"] as? [String: Int] ?? [:]
                let n = (c["todos"] ?? 0) + (c["replies"] ?? 0)
                NSApp.dockTile.badgeLabel = n > 0 ? String(n) : nil
                self.tell(d["notices"] as? [[String: Any]] ?? [])
            }
        }.resume()
    }

    func tell(_ notices: [[String: Any]]) {
        let last = UserDefaults.standard.integer(forKey: "lastNotice")
        var top = last
        for n in notices {
            guard let id = n["id"] as? Int, id > last else { continue }
            top = max(top, id)
            if NSApp.isActive && window.isVisible { continue }
            let c = UNMutableNotificationContent()
            c.title = n["title"] as? String ?? ""
            c.body = n["body"] as? String ?? ""
            c.sound = .default
            if let item = n["item_id"] as? String { c.userInfo = ["item": item] }
            UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: "notice-\(id)", content: c, trigger: nil))
        }
        if top != last { UserDefaults.standard.set(top, forKey: "lastNotice") }
    }

    func userNotificationCenter(_ c: UNUserNotificationCenter, didReceive r: UNNotificationResponse,
                                withCompletionHandler done: @escaping () -> Void) {
        reopen()
        if let item = r.notification.request.content.userInfo["item"] as? String {
            if let u = web.url, String(u.port ?? 0) == port {
                web.callAsyncJavaScript("openNotice(id)", arguments: ["id": item], in: nil, in: .page)
            } else { web.load(URLRequest(url: home)) }   // 正看着别人：先回到自己这边
        }
        done()
    }

    // MARK: 窗口

    func reopen() {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldHandleReopen(_ s: NSApplication, hasVisibleWindows f: Bool) -> Bool { reopen(); return true }
    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { false }   // 关窗口只是收起来

    // MARK: 链接：本机页面留在窗口里，其余交给默认浏览器

    var people = Set<Int>()   // 这台电脑上每个人的端口，来自 /api/humans

    func isHome(_ u: URL) -> Bool {
        guard u.scheme == "http", u.host == "127.0.0.1", let p = u.port else { return false }
        return String(p) == port || people.contains(p)
    }

    func loadPeople() {
        URLSession.shared.dataTask(with: home.appendingPathComponent("api/humans")) { data, _, _ in
            guard let d = data.flatMap({ try? JSONSerialization.jsonObject(with: $0) }) as? [String: Any],
                  let list = d["humans"] as? [[String: Any]] else { return }
            DispatchQueue.main.async { self.people = Set(list.compactMap { $0["port"] as? Int }) }
        }.resume()
    }

    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler h: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let u = a.request.url, !isHome(u), u.scheme != "about" else { return h(.allow) }
        if u.scheme == "http", u.host == "127.0.0.1", u.port != nil, people.isEmpty || a.navigationType == .other {   // 可能是刚建的人，问一次再决定
            h(.cancel)
            URLSession.shared.dataTask(with: home.appendingPathComponent("api/humans")) { data, _, _ in
                let d = data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]
                let ports = Set((d?["humans"] as? [[String: Any]] ?? []).compactMap { $0["port"] as? Int })
                DispatchQueue.main.async {
                    self.people = ports
                    if self.isHome(u) { w.load(URLRequest(url: u)) } else { self.openOutside(u) }
                }
            }.resume()
            return
        }
        openOutside(u)
        h(.cancel)
    }

    func webView(_ w: WKWebView, createWebViewWith c: WKWebViewConfiguration, for a: WKNavigationAction, windowFeatures f: WKWindowFeatures) -> WKWebView? {
        if let u = a.request.url { openOutside(u) }
        return nil
    }

    func openOutside(_ u: URL) {
        if u.scheme == "http" || u.scheme == "https" { NSWorkspace.shared.open(u) }
    }

    // MARK: 菜单

    @objc func go(_ m: NSMenuItem) {
        reopen()
        web.callAsyncJavaScript("location.hash = t", arguments: ["t": tabs[m.tag].1], in: nil, in: .page)
    }

    @objc func reload() { loaded = false; web.load(URLRequest(url: web.url.flatMap { isHome($0) ? $0 : nil } ?? home)) }
    @objc func openWindow() { reopen() }

    func buildMenu() {
        let bar = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) {
            let top = NSMenuItem(), m = NSMenu(title: title)
            items.forEach(m.addItem)
            top.submenu = m
            bar.addItem(top)
        }
        func it(_ t: String, _ a: Selector?, _ k: String, tag: Int = 0, mine: Bool = false) -> NSMenuItem {
            let i = NSMenuItem(title: t, action: a, keyEquivalent: k)
            i.tag = tag
            if mine { i.target = self }
            return i
        }
        add("me", [it("隐藏 me", #selector(NSApplication.hide(_:)), "h"), .separator(),
                   it("退出 me", #selector(NSApplication.terminate(_:)), "q")])
        add("编辑", [it("撤销", Selector(("undo:")), "z"), it("重做", Selector(("redo:")), "Z"), .separator(),
                   it("剪切", #selector(NSText.cut(_:)), "x"), it("拷贝", #selector(NSText.copy(_:)), "c"),
                   it("粘贴", #selector(NSText.paste(_:)), "v"), it("全选", #selector(NSText.selectAll(_:)), "a")])
        add("前往", tabs.enumerated().map { it($1.0, #selector(go(_:)), "\($0 + 1)", tag: $0, mine: true) }
            + [.separator(), it("刷新", #selector(reload), "r", mine: true)])
        add("窗口", [it("打开工作台", #selector(openWindow), "0", mine: true), it("最小化", #selector(NSWindow.performMiniaturize(_:)), "m"),
                   it("收起窗口", #selector(NSWindow.performClose(_:)), "w")])
        NSApp.mainMenu = bar
    }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
