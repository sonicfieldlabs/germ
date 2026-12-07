import AppKit
import Foundation

@MainActor
enum GermUpdateChecker {
    private static let repo = "sonicfieldlabs/germ"
    private static let latestAPI = URL(string: "https://api.github.com/repos/sonicfieldlabs/germ/releases/latest")!
    private static let releasesPage = URL(string: "https://github.com/sonicfieldlabs/germ/releases")!

    private struct GitHubRelease: Decodable {
        let tag_name: String
        let html_url: String?
        let name: String?
    }

    static var currentVersion: String {
        Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.9.0"
    }

    static func parseSemver(_ raw: String) -> (Int, Int, Int) {
        let cleaned = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: "^v", with: "", options: .regularExpression)
        let parts = cleaned.split(separator: ".").prefix(3).compactMap { Int($0.prefix(while: \.isNumber)) }
        let major = parts.count > 0 ? parts[0] : 0
        let minor = parts.count > 1 ? parts[1] : 0
        let patch = parts.count > 2 ? parts[2] : 0
        return (major, minor, patch)
    }

    static func checkInteractively() async {
        var request = URLRequest(url: latestAPI, timeoutInterval: 8)
        request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        request.setValue("sonicfield-germ-macos/\(currentVersion)", forHTTPHeaderField: "User-Agent")

        let alert = NSAlert()
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
                throw URLError(.badServerResponse)
            }
            let release = try JSONDecoder().decode(GitHubRelease.self, from: data)
            let latest = release.tag_name.replacingOccurrences(of: "^v", with: "", options: .regularExpression)
            if parseSemver(latest) > parseSemver(currentVersion) {
                alert.messageText = "GERM \(latest) is available"
                alert.informativeText = "You are running GERM \(currentVersion). Open the GitHub release to download or run `sfl-update update germ`."
                alert.addButton(withTitle: "Open Release Page")
                alert.addButton(withTitle: "Later")
                if alert.runModal() == .alertFirstButtonReturn {
                    let target = release.html_url.flatMap(URL.init(string:)) ?? releasesPage
                    NSWorkspace.shared.open(target)
                }
            } else {
                alert.messageText = "GERM is up to date"
                alert.informativeText = "Installed version \(currentVersion) matches latest release \(release.tag_name)."
                alert.addButton(withTitle: "OK")
                alert.runModal()
            }
        } catch {
            alert.alertStyle = .warning
            alert.messageText = "Could not check for updates"
            alert.informativeText = "\(error.localizedDescription)\n\nYou can also update via: sfl-update update germ"
            alert.addButton(withTitle: "Open Releases")
            alert.addButton(withTitle: "OK")
            if alert.runModal() == .alertFirstButtonReturn {
                NSWorkspace.shared.open(releasesPage)
            }
        }
    }
}
