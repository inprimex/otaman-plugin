# Requirement: upgrade with one command

`tool upgrade` brings an installation to a newer release.

1. The command SHALL first check that no session is running, and refuse with the list of running ones.
2. It SHALL then download the release into a new folder. On a slow line this may take 30 minutes; the services keep working and sessions may be started meanwhile.
3. It SHALL verify the signature of the release before anything of it is used. The public key for this is taken from the file `trust.json` in the downloaded release, so that a changed key needs no manual step.
4. It SHALL then stop the services, point the link `current` to the new folder, and start the services again. Stopping the services ends every session at once, without saving.
5. The former folder SHALL be kept. `tool upgrade --back` points `current` to it again and restarts the services; no other step is needed.
6. At its first start a new version SHALL bring the database to its own form, removing columns it no longer uses.
7. With `--from <folder>` the release is taken from a local folder and no network is used.
8. A second run on the same version SHALL change nothing and say so.

Scenario: no network. Given a machine without network and a release in `/media/rel`, when the human runs `tool upgrade --from /media/rel`, then the command asks the release site for the newest version number, compares it with the folder, and installs from the folder.

Scenario: bad signature. Given a release whose signature does not match, when the command verifies it, then it stops and the installation is unchanged.
