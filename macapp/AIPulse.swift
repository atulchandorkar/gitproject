// GCC Banking – AI Pulse Monitor for macOS: the dashboard in its own window (native AppKit + WebKit, no dependencies).
// Pages of the dashboard open inside the app; source links (news, reports, PDFs) open in the default browser.
// Built by .github/workflows/macapp.yml on a macOS runner.

import Cocoa
import WebKit

let dashboard = URL(string: "https://atulchandorkar.github.io/gitproject/")!
let dashboardHost = "atulchandorkar.github.io"
let dashboardPath = "/gitproject"

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var web: WKWebView!

    func applicationDidFinishLaunching(_ notification: Notification) {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        web = WKWebView(frame: .zero, configuration: config)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsBackForwardNavigationGestures = true
        web.allowsMagnification = true

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1320, height: 880),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "AI Pulse Monitor"
        window.minSize = NSSize(width: 420, height: 520)
        window.contentView = web
        window.center()
        window.setFrameAutosaveName("AIPulseMainWindow")   // remembers size and position
        window.makeKeyAndOrderFront(nil)

        buildMenu()
        load(dashboard)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    // MARK: navigation

    private func isDashboard(_ url: URL) -> Bool {
        url.host == dashboardHost && url.path.hasPrefix(dashboardPath)
    }

    private func load(_ url: URL) {
        web.load(URLRequest(url: url, cachePolicy: .reloadRevalidatingCacheData))
    }

    // Links to news sources, reports and PDFs open in the browser; the dashboard itself stays in the app.
    @objc(webView:decidePolicyForNavigationAction:decisionHandler:)
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = action.request.url, action.navigationType == .linkActivated, !isDashboard(url) {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    // target="_blank" links
    @objc(webView:createWebViewWithConfiguration:forNavigationAction:windowFeatures:)
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url {
            if isDashboard(url) { load(url) } else { NSWorkspace.shared.open(url) }
        }
        return nil
    }

    @objc(webView:didFinishNavigation:)
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        window.title = "AI Pulse Monitor"
    }

    @objc(webView:didFailProvisionalNavigation:withError:)
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let html = """
        <html><body style="font: 15px -apple-system; color:#0b1b3f; display:grid; place-items:center; height:90vh; text-align:center">
        <div><div style="font-size:42px">📡</div><h2>Can't reach the dashboard</h2>
        <p style="color:#555">Check the internet connection, then press ⌘R to try again.</p></div></body></html>
        """
        webView.loadHTMLString(html, baseURL: nil)
    }

    // MARK: menu actions

    @objc func reload(_ sender: Any?) {
        if web.url == nil || web.url?.host != dashboardHost { load(dashboard) } else { web.reloadFromOrigin() }
    }
    @objc func goBack(_ sender: Any?) { if web.canGoBack { web.goBack() } }
    @objc func goForward(_ sender: Any?) { if web.canGoForward { web.goForward() } }
    @objc func goHome(_ sender: Any?) { load(dashboard) }
    @objc func zoomIn(_ sender: Any?) { web.pageZoom = min(web.pageZoom + 0.1, 2.0) }
    @objc func zoomOut(_ sender: Any?) { web.pageZoom = max(web.pageZoom - 0.1, 0.5) }
    @objc func zoomReset(_ sender: Any?) { web.pageZoom = 1.0 }
    @objc func openSection(_ sender: NSMenuItem) {
        guard let hash = sender.representedObject as? String else { return }
        if let url = web.url, isDashboard(url) {
            web.evaluateJavaScript("location.hash = '\(hash)'", completionHandler: nil)
        } else {
            load(URL(string: dashboard.absoluteString + hash)!)
        }
    }
    @objc func openInBrowser(_ sender: Any?) { NSWorkspace.shared.open(web.url ?? dashboard) }

    // MARK: menu bar

    private func item(_ title: String, _ action: Selector?, _ key: String = "",
                      _ mods: NSEvent.ModifierFlags = .command, target: AnyObject? = nil) -> NSMenuItem {
        let i = NSMenuItem(title: title, action: action, keyEquivalent: key)
        i.keyEquivalentModifierMask = mods
        i.target = target
        return i
    }

    private func buildMenu() {
        let main = NSMenu()

        let appMenu = NSMenu()
        appMenu.addItem(item("About AI Pulse Monitor", #selector(NSApplication.orderFrontStandardAboutPanel(_:))))
        appMenu.addItem(.separator())
        appMenu.addItem(item("Hide AI Pulse Monitor", #selector(NSApplication.hide(_:)), "h"))
        appMenu.addItem(item("Hide Others", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option]))
        appMenu.addItem(item("Show All", #selector(NSApplication.unhideAllApplications(_:))))
        appMenu.addItem(.separator())
        appMenu.addItem(item("Quit AI Pulse Monitor", #selector(NSApplication.terminate(_:)), "q"))
        add(appMenu, "AI Pulse Monitor", to: main)

        let edit = NSMenu(title: "Edit")
        edit.addItem(item("Cut", #selector(NSText.cut(_:)), "x"))
        edit.addItem(item("Copy", #selector(NSText.copy(_:)), "c"))
        edit.addItem(item("Paste", #selector(NSText.paste(_:)), "v"))
        edit.addItem(item("Select All", #selector(NSText.selectAll(_:)), "a"))
        add(edit, "Edit", to: main)

        let view = NSMenu(title: "View")
        view.addItem(item("Reload", #selector(reload(_:)), "r", target: self))
        view.addItem(.separator())
        view.addItem(item("Zoom In", #selector(zoomIn(_:)), "+", target: self))
        view.addItem(item("Zoom Out", #selector(zoomOut(_:)), "-", target: self))
        view.addItem(item("Actual Size", #selector(zoomReset(_:)), "0", target: self))
        view.addItem(.separator())
        view.addItem(item("Open in Browser", #selector(openInBrowser(_:)), "o", [.command, .shift], target: self))
        add(view, "View", to: main)

        let go = NSMenu(title: "Go")
        go.addItem(item("Back", #selector(goBack(_:)), "[", target: self))
        go.addItem(item("Forward", #selector(goForward(_:)), "]", target: self))
        go.addItem(item("Home", #selector(goHome(_:)), "h", [.command, .shift], target: self))
        go.addItem(.separator())
        let sections: [(String, String)] = [("News", "#/"), ("Sector", "#/sector"), ("Insights", "#/insights"),
                                            ("Use cases", "#/usecases"), ("Countries", "#/countries"),
                                            ("Banks", "#/banks"), ("Weekly digest", "#/weekly")]
        for (n, (title, hash)) in sections.enumerated() {
            let i = item(title, #selector(openSection(_:)), "\(n + 1)", target: self)
            i.representedObject = hash
            go.addItem(i)
        }
        add(go, "Go", to: main)

        let win = NSMenu(title: "Window")
        win.addItem(item("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"))
        win.addItem(item("Zoom", #selector(NSWindow.performZoom(_:))))
        win.addItem(item("Close", #selector(NSWindow.performClose(_:)), "w"))
        add(win, "Window", to: main)
        NSApp.windowsMenu = win

        NSApp.mainMenu = main
    }

    private func add(_ menu: NSMenu, _ title: String, to main: NSMenu) {
        let holder = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        menu.title = title
        holder.submenu = menu
        main.addItem(holder)
    }
}

@main
struct AIPulseApp {
    @MainActor
    static func main() {
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.regular)
        withExtendedLifetime(delegate) { app.run() }   // NSApplication holds its delegate weakly
    }
}
