// swift-tools-version:5.9
import PackageDescription

let package = Package(
    name: "UltronBar",
    platforms: [.macOS(.v13)],
    targets: [
        .executableTarget(
            name: "UltronBar",
            path: "Sources/UltronBar",
            linkerSettings: [.linkedFramework("Carbon")]
        )
    ]
)
