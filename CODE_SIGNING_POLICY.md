# Code signing policy

The installer and `mtsrec.exe` are not signed yet. When they are, the rules below apply.

## What is signed

Only the binaries built from this repository by the [GitHub Actions workflow](.github/workflows/build.yml):
`mtsrec.exe` and the `mtsrec-<version>.msi` installer. Third-party files included in the installer keep
their own signatures (the Python embeddable package is signed by the Python Software Foundation).
Every signing request will be approved manually before a release.

## Team roles

- Committers and reviewers: [Andrea Angeli](https://github.com/angeliandrea)
- Approvers: [Andrea Angeli](https://github.com/angeliandrea)

All accounts with access to this repository and to the signing service use multi-factor authentication.

## Privacy statement

This program will not transfer any information to other networked systems unless specifically requested
by the user or the person installing or operating it.

In detail: on the local network the recorder talks to the ATEM switcher and HyperDeck addresses in its
settings. If one of the two is empty, when the recorder opens it looks for that device among the addresses of
the local network and uses the first one it finds: this sends no data about the user or the computer. The
recorder serves its own page on port 8811, reachable from the other computers of the same network if Windows
Firewall allows it, for markers from a control surface. It never connects to the internet by itself.
The test report is created only when the user presses *Test report…*; the user sees its content, it is
saved on the user's Desktop, and the user decides whether to send it, by email or by uploading it to the
developer's Filemail page, which the program opens in the web browser only when the user presses *Open upload page*. It contains no video, no IP addresses, no computer or user names,
no file paths, no recording, source or file names and no marker text.
