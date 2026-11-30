"""arm-help: every command in one screen, grouped by who runs it and where."""
import sys

from . import cards, ui

SECTIONS = [
    ("Set up", "run once", [("arm-setup install", "everything, from your computer: both sides, the deploy keys, a first job"),
                            ("arm-setup add-worker [address]", "find another computer on your network, check it, and set it up as one more worker; your other installs are not touched"),
                            ("arm-setup client", "set up your computer: config, SSH key login, the two private repositories"),
                            ("arm-setup server", "turn a clean Ubuntu or Debian machine into a worker (run as root on it)"),
                            ("arm-setup audit", "check a server against its configuration, read-only"),
                            ("arm-setup uninstall", "remove the install from the server (preview first; the protections stay)"),
                            ("arm-setup demo", "try the question and protection screens on sample content; nothing is saved")]),
    ("Send work", "on your computer", [("arm-run submit <class>", "queue a job and wait for its result"),
                                       ("arm-run jobs", "your recent jobs, and the ones waiting for your approval"),
                                       ("arm-run classes", "what the worker can run today"),
                                       ("arm-run where <class>", "with several workers: which one a job would go to, and why (arm-run submit chooses the same way; --worker NAME forces one)"),
                                       ("arm-run patch <job>", "show the patch a write-capable job returned, and apply it here after a look"),
                                       ("arm-run offload ...", "find out which of your commands are worth running on the worker")]),
    ("Run it", "from your computer; approvals and orders are signed here, no login", [("arm-admin status | check | workers | locate | watch", "the worker's health, the connection to it, a comparison of your workers, finding a worker whose address changed, and alerts when one locks, goes quiet or cannot be reached"),
                                              ("arm-admin wake | audit | tripwire-test", "wake a worker now, check it against its configuration, or prove its tripwire (every worker, or --worker NAME)"),
                                              ("arm-admin review | approve", "look at waiting jobs, then approve exactly what you saw"),
                                              ("arm-admin cancel | kill", "stop a job that has not started, or one that is running"),
                                              ("arm-admin quarantine | unlock | output | received", "look at a security hold, clear it, read a failed command's output, see every job the Direct key sent"),
                                              ("arm-admin adopt | retire | class | proposals", "add or remove job classes, see or change what a class may do (approval tier, network, tool folders), and merge the changes waiting on branches"),
                                              ("arm-admin action add | remove | list | action-hash", "register, remove or list commands that run as root; print a program's fingerprint"),
                                              ("arm-admin theme", "show the colour roles and where the theme came from"),
                                              ("arm-admin diff | apply | update | clean", "see and install a release, with a health check and a way back; update looks for a newer one; clean clears old signed approvals")]),
    ("On the worker", "after SSH, or through arm-admin", [("arm-worker status | show | review | approve ...", "the worker's own commands (always arm-worker, whatever the install is called)"),
                                                          ("sudo arm-update --rev <commit>", "install a release (arm-admin apply runs this for you)")]),
]


def main(argv=None):
    rows = []
    for title, where, items in SECTIONS:
        rows += [cards.Heading(f"{title} ({where})")] + [(cards.Cmd(cmd), what) for cmd, what in items]
    rows += [cards.Heading("More")] + [(cards.Cmd(c), "every command with its options and examples") for c in ("arm-run help", "arm-admin help", "arm-setup help")]
    ui.say("armada", "Offload slow jobs to a spare machine on your network.", "\n", *rows, tag="HELP", color=ui.PRIMARY, stream=sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
