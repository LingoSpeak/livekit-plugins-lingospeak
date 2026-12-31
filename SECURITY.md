# Security

## Reporting a vulnerability

Please report suspected vulnerabilities privately through GitHub's
private vulnerability reporting for this repository (the repository's
Security tab, "Report a vulnerability"). That reaches the maintainers
without opening a public issue. Please do not report a suspected
vulnerability in a public issue, pull request, or discussion.

Include, where you can: the affected package and version, what an
attacker would need to control, and a minimal reproduction. We aim to
acknowledge reports within a few business days, and to coordinate a
fix and disclosure timeline with you before anything is published.

Supported versions: fixes land on the latest published release of each
package. Please reproduce a suspected issue against that version first.

## Accepted dependency advisories

The Node package's install tree has carried four moderate advisories
(GHSA-qxr8-q827-836c, GHSA-c6wh-w8c3-cv3g, GHSA-g3hv-75wg-m249 and
GHSA-c859-jr93-m5j4) in a transitive dependency of an upstream package.
That dependency is used only by the upstream package's own build-time
checking. The code shipped in this package never executes it at runtime,
and nothing in this package passes attacker-controlled input to it, so
the advisories are not reachable through the shipped avatar code.

This repository pins fixed versions of the affected packages through
install overrides, and its lockfile audit is clean. Overrides declared by
an installed package do not propagate to everyone who installs it, so a
fresh install of a published build may still report these findings until
the upstream package updates its dependency. No action is needed to run
this package safely; the findings do not affect the avatar audio or video
paths. The pin is removed once upstream ships the fix in its own
dependency range.
