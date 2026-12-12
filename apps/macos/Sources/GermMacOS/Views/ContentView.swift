import SwiftUI
import WebKit

/// Holds a weak reference to the embedded dashboard WebView.
final class WebViewHolder: ObservableObject {
    weak var webView: WKWebView?
}

/// The window IS the daemon's dashboard — the exact page a browser shows,
/// embedded, so the mac app and the web dashboard can never diverge: same
/// Chamber, same modules, same server-side sessions, one instance. The only
/// native overlay is a Start button when the daemon is offline.
struct ContentView: View {
    @EnvironmentObject private var store: ShellStore
    @StateObject private var web = WebViewHolder()

    var body: some View {
        ZStack {
            DashboardWebView(
                online: store.daemonOnline,
                urlString: store.dashboardURL,
                reloadToken: store.reloadToken,
                holder: web,
                appearance: store.dashboardAppearance,
                onAppearanceChange: { theme, accent in
                    store.updateAppearance(theme: theme, accent: accent)
                }
            )
            .id(store.dashboardURL)

            if !store.daemonOnline {
                offlineOverlay
            }

            VStack(spacing: 0) {
                WindowDragRegion()
                    .frame(height: 32)
                    .padding(.leading, 80)
                Spacer(minLength: 0)
            }
        }
        .background(chromeBackground.ignoresSafeArea())
        .preferredColorScheme(store.preferredColorScheme)
    }

    private var chromeBackground: Color {
        store.appearanceMode == "dark"
            ? Color(red: 0.106, green: 0.106, blue: 0.098)
            : Color(red: 0.965, green: 0.965, blue: 0.957)
    }

    private var offlineOverlay: some View {
        VStack(spacing: 12) {
            Text("germ daemon offline")
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(.secondary)
            Button(store.isStartingDaemon ? "Starting…" : "Start daemon") {
                Task {
                    await store.startDaemon()
                }
            }
            .disabled(store.isStartingDaemon)
            if let message = store.errorMessage, !message.isEmpty {
                Text(message)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: 360)
                    .multilineTextAlignment(.center)
            }
        }
        .padding(28)
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        .shadow(color: .black.opacity(0.10), radius: 28, y: 12)
    }
}

struct DashboardWebView: NSViewRepresentable {
    let online: Bool
    let urlString: String
    let reloadToken: Int
    let holder: WebViewHolder
    let appearance: DashboardAppearance
    let onAppearanceChange: (String?, String?) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(dashboardURL: URL(string: urlString))
    }

    func makeNSView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        configuration.defaultWebpagePreferences.allowsContentJavaScript = true
        // Mark the page as running inside the native shell (available for
        // dashboard-side affordances later).
        let controller = WKUserContentController()
        controller.addUserScript(WKUserScript(
            source: initialAppearanceScript,
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        ))
        controller.add(context.coordinator, name: "germShell")
        configuration.userContentController = controller

        let webView = ProtectedDashboardView(frame: .zero, configuration: configuration)
        webView.setValue(false, forKey: "drawsBackground")
        webView.uiDelegate = context.coordinator
        webView.navigationDelegate = context.coordinator
        webView.allowsBackForwardNavigationGestures = true
        holder.webView = webView
        context.coordinator.onAppearanceChange = onAppearanceChange
        context.coordinator.lastAppearance = appearance
        context.coordinator.pendingAppearance = appearance
        DashboardProtection.views.add(webView)
        context.coordinator.lastReloadToken = reloadToken
        return webView
    }

    func updateNSView(_ webView: WKWebView, context: Context) {
        holder.webView = webView
        context.coordinator.onAppearanceChange = onAppearanceChange
        context.coordinator.pushAppearance(appearance, to: webView)
        // Only bootstrap an empty view. A transient health failure must never
        // replace a live audio graph when the daemon becomes reachable again.
        let initial = online && !webView.isLoading && webView.url == nil
        if initial || context.coordinator.lastReloadToken != reloadToken {
            context.coordinator.lastReloadToken = reloadToken
            if let url = URL(string: urlString) {
                webView.load(URLRequest(url: url))
            }
        }
    }

    static func dismantleNSView(_ webView: WKWebView, coordinator: Coordinator) {
        DashboardProtection.views.remove(webView)
        webView.configuration.userContentController.removeScriptMessageHandler(forName: "germShell")
    }

    private var initialAppearanceScript: String {
        let theme = appearance.theme == "dark" ? "dark" : "light"
        let accent = GermAppearancePalette.normalizedAccent(appearance.accent)
        return """
        window.__germNative = true;
        try {
          if (!localStorage.getItem('germinator-theme')) localStorage.setItem('germinator-theme', '\(theme)');
          if (!localStorage.getItem('germinator-accent')) localStorage.setItem('germinator-accent', '\(accent)');
          document.documentElement.setAttribute('data-theme', localStorage.getItem('germinator-theme') || '\(theme)');
        } catch (_) {
          document.documentElement.setAttribute('data-theme', '\(theme)');
        }
        """
    }

    final class Coordinator: NSObject, WKUIDelegate, WKNavigationDelegate, WKDownloadDelegate, WKScriptMessageHandler {
        var lastReloadToken = 0
        var onAppearanceChange: ((String?, String?) -> Void)?
        var lastAppearance: DashboardAppearance?
        var pendingAppearance: DashboardAppearance?
        private let dashboardURL: URL?
        private var downloadDestinations: [ObjectIdentifier: URL] = [:]

        init(dashboardURL: URL?) {
            self.dashboardURL = dashboardURL
        }

        func userContentController(
            _ userContentController: WKUserContentController,
            didReceive message: WKScriptMessage
        ) {
            guard message.name == "germShell",
                  let body = message.body as? [String: Any],
                  body["action"] as? String == "appearance" else {
                return
            }
            onAppearanceChange?(body["theme"] as? String, body["accent"] as? String)
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            guard let pendingAppearance, pendingAppearance != lastAppearance else { return }
            pushAppearance(pendingAppearance, to: webView)
        }

        func pushAppearance(_ appearance: DashboardAppearance, to webView: WKWebView) {
            pendingAppearance = appearance
            guard appearance != lastAppearance, !webView.isLoading else { return }
            guard let data = try? JSONEncoder().encode(appearance),
                  let json = String(data: data, encoding: .utf8) else {
                return
            }
            webView.evaluateJavaScript("window.germNativeAppearance?.(\(json));") { [weak self] _, error in
                guard error == nil else { return }
                self?.lastAppearance = appearance
            }
        }

        // The Chamber's hardware-record module uses getUserMedia; grant the
        // in-page prompt (the macOS microphone permission still applies).
        func webView(
            _ webView: WKWebView,
            requestMediaCapturePermissionFor origin: WKSecurityOrigin,
            initiatedByFrame frame: WKFrameInfo,
            type: WKMediaCaptureType,
            decisionHandler: @escaping (WKPermissionDecision) -> Void
        ) {
            let isDashboard = matchesDashboardOrigin(
                scheme: origin.protocol,
                host: origin.host,
                port: origin.port
            )
            decisionHandler(type == .microphone && isDashboard ? .grant : .deny)
        }

        // target=_blank links (API docs, /files reveals) open in the default
        // browser so the embedded dashboard never navigates away.
        func webView(
            _ webView: WKWebView,
            createWebViewWith configuration: WKWebViewConfiguration,
            for navigationAction: WKNavigationAction,
            windowFeatures: WKWindowFeatures
        ) -> WKWebView? {
            if let url = navigationAction.request.url {
                NSWorkspace.shared.open(url)
            }
            return nil
        }

        // Preserve the browser dashboard's download behavior. Without a
        // navigation/download delegate, WKWebView may navigate to generated
        // WAV/JSON/GWT data instead of saving it.
        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
        ) {
            if navigationAction.shouldPerformDownload {
                decisionHandler(.download)
                return
            }
            if navigationAction.targetFrame?.isMainFrame == true,
               let url = navigationAction.request.url,
               !matchesDashboardOrigin(url) {
                NSWorkspace.shared.open(url)
                decisionHandler(.cancel)
                return
            }
            decisionHandler(.allow)
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationResponse: WKNavigationResponse,
            decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
        ) {
            decisionHandler(navigationResponse.canShowMIMEType ? .allow : .download)
        }

        func webView(
            _ webView: WKWebView,
            navigationAction: WKNavigationAction,
            didBecome download: WKDownload
        ) {
            download.delegate = self
        }

        func webView(
            _ webView: WKWebView,
            navigationResponse: WKNavigationResponse,
            didBecome download: WKDownload
        ) {
            download.delegate = self
        }

        func download(
            _ download: WKDownload,
            decideDestinationUsing response: URLResponse,
            suggestedFilename: String,
            completionHandler: @escaping (URL?) -> Void
        ) {
            guard let destination = availableDownloadURL(for: suggestedFilename) else {
                completionHandler(nil)
                return
            }
            downloadDestinations[ObjectIdentifier(download)] = destination
            completionHandler(destination)
        }

        func downloadDidFinish(_ download: WKDownload) {
            downloadDestinations[ObjectIdentifier(download)] = nil
        }

        func download(
            _ download: WKDownload,
            didFailWithError error: Error,
            resumeData: Data?
        ) {
            downloadDestinations[ObjectIdentifier(download)] = nil
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            webView.reload()
        }

        private func availableDownloadURL(for suggestedFilename: String) -> URL? {
            let fileManager = FileManager.default
            guard let downloads = fileManager.urls(
                for: .downloadsDirectory,
                in: .userDomainMask
            ).first else {
                return nil
            }

            let safeName = URL(fileURLWithPath: suggestedFilename).lastPathComponent
            let initialName = safeName.isEmpty ? "germ-download" : safeName
            var candidate = downloads.appendingPathComponent(initialName, isDirectory: false)
            guard fileManager.fileExists(atPath: candidate.path) else { return candidate }

            let source = URL(fileURLWithPath: initialName)
            let fileExtension = source.pathExtension
            let stem = source.deletingPathExtension().lastPathComponent
            for suffix in 2...10_000 {
                let numberedName = fileExtension.isEmpty
                    ? "\(stem) (\(suffix))"
                    : "\(stem) (\(suffix)).\(fileExtension)"
                candidate = downloads.appendingPathComponent(numberedName, isDirectory: false)
                if !fileManager.fileExists(atPath: candidate.path) {
                    return candidate
                }
            }
            return nil
        }

        private func matchesDashboardOrigin(_ url: URL) -> Bool {
            guard let scheme = url.scheme, let host = url.host else { return false }
            return matchesDashboardOrigin(
                scheme: scheme,
                host: host,
                port: url.port ?? defaultPort(for: scheme)
            )
        }

        private func matchesDashboardOrigin(scheme: String, host: String, port: Int) -> Bool {
            guard let dashboardURL,
                  let dashboardScheme = dashboardURL.scheme,
                  let dashboardHost = dashboardURL.host else {
                return false
            }
            let dashboardPort = dashboardURL.port ?? defaultPort(for: dashboardScheme)
            let originPort = port == 0 ? defaultPort(for: scheme) : port
            return scheme.caseInsensitiveCompare(dashboardScheme) == .orderedSame
                && host.caseInsensitiveCompare(dashboardHost) == .orderedSame
                && originPort == dashboardPort
        }

        private func defaultPort(for scheme: String) -> Int {
            scheme.caseInsensitiveCompare("https") == .orderedSame ? 443 : 80
        }
    }
}
