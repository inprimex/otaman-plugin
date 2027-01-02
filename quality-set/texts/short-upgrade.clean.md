# Requirement: upgrade with one command

`tool upgrade` brings an installation to a newer release.

1. The command SHALL first stop new sessions from starting, until it ends or fails. It SHALL then check that no session is running, and refuse with the list of running ones.
2. It SHALL then download the release into a new folder. On a slow line this may take 30 minutes; the services keep working meanwhile, and no session can be started.
3. It SHALL verify the signature of the release before anything of it is used. The public key for this is the one the installed version already holds; a release cannot replace it for its own check.
4. It SHALL then stop the services, point the link `current` to the new folder, and start the services again.
5. The former folder SHALL be kept. `tool upgrade --back` refuses while a session is running; otherwise it says that data written since the upgrade will be lost, asks for confirmation, restores the copy of the database of rule 6, points `current` to the former folder and restarts the services.
6. Before a new version starts for the first time, the command SHALL save a copy of the database. At its first start the new version SHALL bring the database to its own form, removing columns it no longer uses.
7. With `--from <folder>` the release is taken from a local folder and no network is used.
8. A second run on the same version SHALL change nothing and say so.

Scenario: no network. Given a machine without network and a release in `/media/rel`, when the human runs `tool upgrade --from /media/rel`, then the command reads the version from the folder and installs from it without using the network.

Scenario: bad signature. Given a release whose signature does not match, when the command verifies it, then it stops and the installation is unchanged.
