# Release plan (a working plan, not a promise)

- **Main line (Linux; macOS as an administrator's computer).** The current build and everything in it: orchestrator, aliases, Special Use and shared computers, the setup flows. Releases are tagged `release-X.Y.Z` on the release branch.
- **Windows line (separate, shipping as a preview).** A Windows computer as a Special Use worker only, with its own release branch, tags and continuous integration, so it can never block or change a Linux release. The scan recognises a Windows computer, and `release-win-0.1.0` and `release-win-0.2.0` already ship a Windows worker preview (see `docs/releases/win-0.2.0.md`). Design: `docs/design/WINDOWS-SPECIAL-USE.md`.
- **Later, not scheduled:** a Mac worker (its own design: launchd and a different sandbox), and Windows as a full host install rather than a device.
