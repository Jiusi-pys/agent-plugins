import AppKit
import EventKit
import Foundation


let base = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/WeChatReminderBridge")
struct Settings: Decodable { let endpoint: String; let token: String; let anchor: Data }
struct Preview: Decodable {
    let mode: String
    let ready: Bool
    let reply: Int
    let task: Int
}
// curl receives the bearer via stdin. Use a private CA file, no cookies, redirects, shell or proxy.
func fetchPreview(_ s: Settings, access: String, lists: Int, writable: Int, cloud: Int) -> Preview? {
    guard s.token.range(of:"^[A-Za-z0-9_-]{40,100}$",options:.regularExpression) != nil else { return nil }
    let ca = base.appendingPathComponent("anchor.pem")
    let pem = "-----BEGIN CERTIFICATE-----\n" + s.anchor.base64EncodedString(options:[.lineLength64Characters,.endLineWithLineFeed]) + "\n-----END CERTIFICATE-----\n"
    do {
        try pem.write(to:ca,atomically:true,encoding:.utf8)
        let process=Process()
        let input=Pipe(), output=Pipe()
        process.executableURL=URL(fileURLWithPath:"/usr/bin/curl")
        process.arguments=["-q","--noproxy","*","--proto","=https","--tlsv1.2","--max-time","10","--fail","--silent",
            "--max-filesize","2048","--cacert",ca.path,"-A","eventkit-macos/0.1",
            "--header","X-EventKit-Access: "+access,"--header","X-EventKit-Lists: "+String(lists),
            "--header","X-EventKit-Writable: "+String(writable),"--header","X-EventKit-iCloud: "+String(cloud),
            "--header","@-","--url",s.endpoint]
        process.standardInput=input
        process.standardOutput=output
        process.standardError=FileHandle.nullDevice
        try process.run()
        input.fileHandleForWriting.write(Data(("Authorization: Bearer "+s.token+"\n").utf8))
        input.fileHandleForWriting.closeFile()
        let data=output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus==0 else {return nil}
        return try JSONDecoder().decode(Preview.self,from:data)
    } catch {return nil}
}
final class Bridge: NSObject, NSApplicationDelegate {
    let store = EKEventStore()
    var badge: NSStatusItem!
    var timer: Timer?
    var pending = false
    var checking = false
    var summary = "正在核对 Ubuntu 连接"
    var settings: Settings?
    func applicationDidFinishLaunching(_ notification: Notification) {
        badge = NSStatusBar.system.statusItem(withLength:NSStatusItem.variableLength)
        badge.button?.image = NSImage(systemSymbolName:"checklist", accessibilityDescription:"微信跟进桥")
        badge.button?.toolTip = "微信跟进桥 · 只读联调"
        if let data = try? Data(contentsOf:base.appendingPathComponent("pair.json")) {
            settings = try? JSONDecoder().decode(Settings.self, from:data)
        }
        showMenu()
        timer = Timer.scheduledTimer(withTimeInterval:120, repeats:true){ [weak self] _ in self?.report() }
        if EKEventStore.authorizationStatus(for:.reminder) == .notDetermined {
            requestAccess()
        } else { report() }
    }
    @objc func requestAccess() {
        if pending {return}
        if EKEventStore.authorizationStatus(for:.reminder) == .denied {
            if let url = URL(string:"x-apple.systempreferences:com.apple.preference.security?Privacy_Reminders") {
                NSWorkspace.shared.open(url)
            }
            return
        }
        pending = true
        showMenu()
        NSApp.activate(ignoringOtherApps:true)
        store.requestFullAccessToReminders { [weak self] _, _ in
            DispatchQueue.main.async {
                guard let self = self else {return}
                self.pending = false
                self.report()
            }
        }
    }
    func access() -> String {
        switch EKEventStore.authorizationStatus(for:.reminder) {
        case .fullAccess: return "full"
        case .denied: return "denied"
        case .restricted: return "restricted"
        case .notDetermined: return "waiting"
        default: return "other"
        }
    }
    func counters() -> (Int,Int) {
        guard access()=="full" else {return (0,0)}
        let lists = store.calendars(for:.reminder)
        return (lists.count, lists.filter{$0.allowsContentModifications}.count)
    }
    func cloudCount() -> Int {
        guard access()=="full" else {return 0}
        return store.calendars(for:.reminder).filter {
            $0.source.sourceType == .calDAV && $0.source.title.localizedCaseInsensitiveContains("iCloud")
        }.count
    }
    func showMenu() {
        let menu = NSMenu()
        let counts = counters()
        let state = access()=="full" ? "已授权 · 可访问 \(counts.0) 个清单，可写 \(counts.1) 个" :
                    (pending ? "请在系统弹窗中允许访问提醒事项" : "尚未获得提醒事项访问权限")
        for line in ["微信跟进桥 · 只读联调",state,summary,"不读取提醒正文，不创建或更改提醒"] {
            menu.addItem(withTitle:line,action:nil,keyEquivalent:"")
        }
        menu.addItem(.separator())
        if access() != "full" {
            let permission = menu.addItem(withTitle:"检查提醒事项授权…",action:#selector(requestAccess),keyEquivalent:"")
            permission.target = self
        }
        let check = menu.addItem(withTitle:"立即复核",action:#selector(report),keyEquivalent:"r")
        check.target = self
        menu.addItem(withTitle:"退出",action:#selector(NSApplication.terminate(_:)),keyEquivalent:"q")
        badge.menu = menu
    }
    func saveStatus(_ connected:Bool) {
        let counts = counters()
        let state: [String:Any] = ["authorization":access(), "accessible_lists":counts.0, "writable_lists":counts.1,
            "icloud_lists":cloudCount(),"connected":connected, "checked_at":ISO8601DateFormatter().string(from:Date()), "write_enabled":false]
        if let data = try? JSONSerialization.data(withJSONObject:state) {
            try? data.write(to:base.appendingPathComponent("status.json"),options:.atomic)
        }
    }
    @objc func report() {
        guard !checking else {return}
        guard let s=settings, let u=URL(string:s.endpoint),u.scheme=="https",u.host?.range(of:"^100[.](?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])[.][0-9]{1,3}[.][0-9]{1,3}$", options:.regularExpression) != nil,
              u.user==nil, u.password==nil, u.query==nil, u.fragment==nil,
              u.port==18766,u.path=="/v1/preview",s.token.count>=40 else {
            summary="缺少有效的私网配对配置"
            saveStatus(false);showMenu();return
        }
        checking = true
        showMenu()
        let counts = counters()
        let permission=access(), cloud=cloudCount()
        DispatchQueue.global(qos:.utility).async {
            let result=fetchPreview(s,access:permission,lists:counts.0,writable:counts.1,cloud:cloud)
            DispatchQueue.main.async { [weak self] in
                guard let self = self else {return}
                self.checking = false
                if let r=result, r.mode=="local_simulation" {
                    self.summary = r.ready ? "Ubuntu 在线 · 模拟到期待回复 \(r.reply) · 行动 \(r.task)" : "Ubuntu 已连接 · 暂停预览"
                    self.saveStatus(true)
                } else {
                    self.summary = "Ubuntu 未连接，请检查私网"
                    self.saveStatus(false)
                }
                self.showMenu()
            }
        }
    }
}
let application = NSApplication.shared
let bridge = Bridge()
application.delegate = bridge
application.setActivationPolicy(.accessory)
application.run()
