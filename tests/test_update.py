"""update.sh, the real script: what it refuses, and killed at each of its steps and run again.
Docker and the release page are stood in. The keys are made for the test, open nothing, and are gone when it ends."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "update.sh").read_text()
APP = SCRIPT.split("\nAPP=")[1].split("\n")[0]
NAME = f"open-mcp-{APP}"

# Every command the script calls goes through this first: it counts, and kills the script where the test says.
STEP = r"""#!/bin/sh
name=${0##*/}
read -r n <"$S/n"; n=$((n + 1)); echo $n >"$S/n"
echo "$n $name $*" >>"$S/log"
run() { if [ -x "$S/fake/$name" ]; then "$S/fake/$name" "$@"; else PATH=$REAL "$name" "$@"; fi; }
[ "$FAIL" = "" ] || case "$name $*" in $FAIL) exit "${FAIL_CODE:-1}" ;; esac
[ "$n" = "$AT" ] || { run "$@"; exit; }
case "$MODE$name" in after*) run "$@" ;; halfrm) PATH=$REAL rm -rf before-update/data/* before-update/commit ;;
  halfgit) echo half >MARK; echo lock >.git/index.lock ;;
  term*) kill -TERM "$(cat "$S/pid")"; exit 1 ;; esac
read -r pid <"$S/pid"; kill -9 "$pid"; exit 1
"""
DOCKER = r"""#!/bin/sh
export PATH=$REAL
image() { sed -n 's/^IMAGE=.*@sha256:\(.\).*/\1/p' .env; }
case "$*" in
  pull*) ;;
  "compose --project-directory "*" pull"*)
    compose=""
    while [ "$#" -gt 0 ]; do
      if [ "$1" = -f ]; then compose=$2; break; fi
      shift
    done
    if [ -f "$S/pull-fails" ] && grep -q 'caddy:next@sha256:' "$compose"; then exit 1; fi ;;
  "compose stop"*) echo stopped >"$S/state" ;;
  "compose create"*)
    if [ -f "$S/fail-next-candidate-container" ]; then rm "$S/fail-next-candidate-container"; exit 1; fi
    image >"$S/image"; echo stopped >"$S/state" ;;
  "compose ps -q connector"*) [ "$(cat "$S/state" 2>/dev/null)" = running ] && echo id ;;
  "compose ps -q caddy"*) [ -f "$S/proxy-running" ] && echo proxy-id ;;
  "compose ps -aq"*) [ ! -f "$S/image" ] || { echo id; [ ! -f "$S/oneoff" ] || echo run-id; } ;;
  "compose cp connector:/data/. before-update/data/"*) cp -a "$S/volume/." before-update/data/ ;;
  "compose cp before-update/data/. connector:/data/"*) cp -a before-update/data/. "$S/volume/" ;;
  "volume inspect "*) [ -f "$S/volume-exists" ] ;;
  "compose run"*) rm -rf "$S/volume"; mkdir "$S/volume" ;;
  "cp -a id:/data "*) cp -a "$S/volume" "$4" ;;
  "cp -a "*) case "${3-}${4-}" in *'
'*) exit 1 ;; esac; cp -a "$3" "$S/volume/" ;;
  "compose up -d --no-build --force-recreate caddy")
    cp Caddyfile "$S/proxy-file"
    n=0; [ ! -f "$S/proxy-reloads" ] || read -r n <"$S/proxy-reloads"
    echo $((n + 1)) >"$S/proxy-reloads" ;;
  "compose up"*)
    if [ -f "$S/fail-next-candidate-container" ]; then rm "$S/fail-next-candidate-container"; exit 1; fi
    image >"$S/image"; echo running >"$S/state"
    if [ "$(image)" = b ]; then echo broken >"$S/volume/people"; echo x >"$S/volume/new-file"; [ ! -f "$S/add-oneoff" ] || touch "$S/oneoff"; fi ;;
  *) echo "docker $*: not expected" >&2; exit 1 ;;
esac
"""
CURL = r"""#!/bin/sh
export PATH=$REAL
local_without_proxy=
previous=
for arg do
  [ "$previous" != --noproxy ] || [ "$arg" != '*' ] || local_without_proxy=yes
  previous=$arg; url=$arg
done
if [ -f "$S/require-no-proxy" ]; then
  case "$*" in
    *127.0.0.1*) [ "$local_without_proxy" = yes ] || exit 5 ;;
  esac
fi
case "$*" in
  *"-X POST"*)
    if [ -f "$S/slow-local-answer" ]; then
      n=0; [ ! -f "$S/local-answers" ] || read -r n <"$S/local-answers"
      n=$((n + 1)); printf '%s\n' "$n" >"$S/local-answers"
      [ "$n" -gt 1 ] && printf 401 || printf 503
    else
      printf 401
    fi ;;
  */healthz*) [ "$(cat "$S/state")" = running ] && [ "$(cat "$S/image")" != b ] && printf '{"status":"ok","app":"%s"}' "$APP" ;;
  */latest*) printf 'http://x/releases/tag/%s' "$(cat "$S/latest")" ;;
  */download/*) while [ "$1" != -o ]; do shift; done; cp "$S/releases/${url##*/download/}" "$2" ;;
esac
"""


@unittest.skipUnless(all(shutil.which(x) for x in ("flock", "git", "ssh-keygen")), "needs flock, git and ssh-keygen")
class UpdateTests(unittest.TestCase):
    """v1 is installed and holds a person; v2 is the next release, good (a digest of c) or bad (of b); v3 is good."""

    def setUp(self):
        self.box = Path(tempfile.mkdtemp(prefix="update-"))
        self.addCleanup(shutil.rmtree, self.box, True)
        self.count = 0
        for name in ("the", "next", "another"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", self.box / name], check=True)

    def key(self, name):
        return 'release namespaces="open-mcp-release" ' + (self.box / f"{name}.pub").read_text()

    def tree(self, second="c", installed=True):
        self.count += 1
        self.s = s = self.box / str(self.count)
        self.home = home = s / "home"
        for d in ("bin", "fake", "releases", "volume", f"x/{NAME}"):
            (s / d).mkdir(parents=True)
        for path, text in ((s / "step", STEP), (s / "fake/docker", DOCKER), (s / "fake/curl", CURL), (s / "fake/sleep", "#!/bin/sh\n")):
            path.write_text(text)
            path.chmod(0o755)
        for name in ("docker", "curl", "sleep", "git", "ssh-keygen", "rm", "cp", "mv", "cat", "touch", "mkdir", "sync", "grep"):
            (s / "bin" / name).symlink_to(s / "step")
        git = self.git = lambda *a, cwd=s / f"x/{NAME}": subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout
        git("init", "-q", "-b", "main")
        shutil.copy(ROOT / "update.sh", s / f"x/{NAME}")
        shutil.copy(ROOT / "compose.yaml", s / f"x/{NAME}")
        shutil.copy(ROOT / "Caddyfile", s / f"x/{NAME}")
        (s / f"x/{NAME}/release-key").write_text(self.key("the"))
        for n, letter in enumerate(("a", second, "d"), 1):
            tag = f"v0.2.{n}"
            (s / f"x/{NAME}/MARK").write_text(tag)
            git("add", "-A")
            git("commit", "-qm", tag)
            git("tag", tag)
            self.publish(tag, letter)
        git("clone", "-q", str(s / f"x/{NAME}"), str(home), cwd=s)
        (home / "connector.toml").write_text("x")
        (s / "volume/people").write_text("person")
        self.latest("v0.2.1")
        if installed:
            self.assertEqual(self.run_().returncode, 0)
            self.latest("v0.2.2")

    def publish(self, tag, letter, name=NAME, signed_tag=None, key="the", namespace="open-mcp-release", repository=f"x/{NAME}"):
        folder = self.s / "releases" / tag
        folder.mkdir(exist_ok=True)
        text = f"{name} {signed_tag or tag}\ncommit {self.git('rev-parse', tag).strip()}\nimage localhost:5000/{repository}@sha256:{letter * 64}\n"
        (folder / "release.txt").write_text(text)
        (folder / "release.txt.sig").unlink(missing_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", self.box / key, "-n", namespace, folder / "release.txt"], check=True, capture_output=True)
        return folder

    def latest(self, tag):
        (self.s / "latest").write_text(tag + "\n")

    def run_(self, at=0, mode="", fail="", args=(), fail_code=1):
        (self.s / "n").write_text("0\n")
        (self.s / "log").write_text("")
        real = os.environ["PATH"]
        env = dict(os.environ, S=str(self.s), REAL=real, PATH=f"{self.s}/bin:{real}", AT=str(at), MODE=mode,
                   FAIL=fail, FAIL_CODE=str(fail_code), APP=APP)
        run = subprocess.run(["/bin/sh", "-c", 'echo $$ >"$S/pid"; exec ./update.sh "$@"', "update.sh", *args],
                             cwd=self.home, env=env, capture_output=True, text=True)
        subprocess.run(["flock", "-w", "20", ".update-lock", "true"], cwd=self.home, check=True)
        return run

    def steps(self):
        return [line.split(" ", 1)[1] for line in (self.s / "log").read_text().splitlines()]

    def is_on(self, tag, image, said=""):
        """The release, its files, its image and the data belong together, it runs, and nothing is left over."""
        here = {"installed": (self.home / ".installed").read_text().strip(), "files": (self.home / "MARK").read_text(),
                "image": (self.s / "image").read_text().strip(), "state": (self.s / "state").read_text().strip(),
                "data": sorted((p.name, p.read_text()) for p in (self.s / "volume").iterdir()),
                "copy": (self.home / "before-update").exists()}
        self.assertEqual(here, {"installed": tag, "files": tag, "image": image, "state": "running",
                                "data": [("people", "person")], "copy": False}, said)

    def kills(self, then, second="c", installed=True, first=None):
        """One case for each step of a run and each way to die there; `then` looks at what the next run makes of it."""
        def begin():
            self.tree(second, installed)
            if first:
                self.assertEqual(self.run_(*first).returncode, -9)

        begin()
        self.run_()
        steps = self.steps()
        for at, step in enumerate(steps, 1):
            if step in steps[max(0, at - 3):at - 1] and step in steps[at:at + 2]:
                continue                                     # the waiting for an answer: its first and last round are enough
            for mode in ("before", "after") + (("half",) if step == "rm -rf before-update" or installed and "checkout" in step else ()):
                with self.subTest(killed=f"{mode} {at}: {step}"):
                    begin()
                    self.assertEqual(self.run_(at, mode).returncode, -9)
                    then()

    def step_of(self, start, second="b"):
        self.tree(second)
        self.run_()
        return next(n for n, step in enumerate(self.steps(), 1) if step.startswith(start))

    def then_a_good_one(self):
        self.latest("v0.2.3")
        self.run_()
        self.is_on("v0.2.3", "d")

    def bad_releases(self):
        """What somebody who holds the release page, but not the key, can put there."""
        def edit(name, old, new):
            path = self.s / "releases/v0.2.2" / name
            self.assertIn(old, path.read_text())
            path.write_text(path.read_text().replace(old, new))

        def moved_tag():
            (self.s / f"x/{NAME}/MARK").write_text("other files")
            self.git("commit", "-qam", "other files")
            self.git("tag", "-f", "v0.2.2")

        release = lambda: self.s / "releases/v0.2.2"
        return {
            "no signature": (lambda: (release() / "release.txt.sig").unlink(), "no signature"),
            "no release.txt": (lambda: (release() / "release.txt").unlink(), "no signature"),
            "an empty signature": (lambda: (release() / "release.txt.sig").write_text(""), "is wrong"),
            "another key": (lambda: self.publish("v0.2.2", "c", key="another"), "is wrong"),
            "our key, but for something else": (lambda: self.publish("v0.2.2", "c", namespace="file"), "is wrong"),
            "something that is no signature": (lambda: (release() / "release.txt.sig").write_text((self.box / "the.pub").read_text()), "is wrong"),
            "the signature of another release": (lambda: shutil.copy(self.s / "releases/v0.2.1/release.txt.sig", release()), "is wrong"),
            "the image changed afterwards": (lambda: edit("release.txt", "c" * 64, "e" * 64), "is wrong"),
            "the commit changed afterwards": (lambda: edit("release.txt", "commit ", "commit 0"), "is wrong"),
            "the tag moved to other files": (moved_tag, "not the signed ones"),
            "an older release under a newer name": (lambda: [shutil.copy(p, release()) for p in (self.s / "releases/v0.2.1").iterdir()], "not this release"),
            "another connector's release": (lambda: self.publish("v0.2.2", "c", name="open-mcp-other"), "not this release"),
            "another repository's image": (lambda: self.publish("v0.2.2", "c", repository="evil/" + NAME), "not this release"),
        }

    def test_what_is_not_signed_is_refused_and_the_version_before_goes_on(self):
        for label in self.bad_releases_names():
            with self.subTest(label):
                self.tree()
                spoil, why = self.bad_releases()[label]
                spoil()
                (self.home / "notify").write_text('#!/bin/sh\necho "$1" >>told\n')
                (self.home / "notify").chmod(0o755)
                run = self.run_()
                self.assertEqual(run.returncode, 1, run.stdout)
                self.is_on("v0.2.1", "a")
                last = (self.home / "update.log").read_text().splitlines()[-1]
                self.assertIn(why, last)
                self.assertIn("Nothing was changed", last)
                self.assertIn(why, (self.home / "told").read_text())
                self.assertFalse([step for step in self.steps() if step.startswith("docker")])
                if label != "the tag moved to other files":
                    self.assertFalse([step for step in self.steps() if " fetch " in step])

    def bad_releases_names(self):
        self.tree()
        return list(self.bad_releases())

    def test_a_first_install_takes_only_a_signed_release(self):
        for label in self.bad_releases_names():
            with self.subTest(label):
                self.tree(installed=False)
                self.latest("v0.2.2")
                self.bad_releases()[label][0]()
                self.assertEqual(self.run_().returncode, 1)
                self.assertFalse((self.s / "image").exists())
                self.assertFalse((self.home / ".installed").exists())

    def test_a_signed_release_may_bring_the_next_key(self):
        self.tree()
        source = self.s / f"x/{NAME}"
        (source / "release-key").write_text(self.key("next"))
        self.git("commit", "-qam", "v0.2.4")
        self.git("tag", "v0.2.4")
        self.publish("v0.2.4", "c")
        self.latest("v0.2.4")
        self.run_()
        self.assertIn("Updated", (self.home / "update.log").read_text().splitlines()[-1])
        (source / "MARK").write_text("v0.2.5")
        self.git("commit", "-qam", "v0.2.5")
        self.git("tag", "v0.2.5")
        self.publish("v0.2.5", "d")
        self.latest("v0.2.5")
        self.assertEqual(self.run_().returncode, 1)           # the old key is over
        self.publish("v0.2.5", "d", key="next")
        self.run_()
        self.is_on("v0.2.5", "d")

    def key_transition(self):
        source = self.s / f"x/{NAME}"
        (source / "release-key.next").write_text(self.key("next"))
        (source / "MARK").write_text("v0.2.4")
        self.git("add", "release-key.next", "MARK")
        self.git("commit", "-qm", "v0.2.4")
        self.git("tag", "v0.2.4")
        self.publish("v0.2.4", "e")
        (source / "MARK").write_text("v0.2.5")
        self.git("commit", "-qam", "v0.2.5")
        self.git("tag", "v0.2.5")
        self.publish("v0.2.5", "f", key="next")
        self.latest("v0.2.5")

    def test_an_install_crosses_a_signing_key_transition_it_missed(self):
        self.tree()
        self.key_transition()
        run = self.run_()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.is_on("v0.2.5", "f", run.stdout + run.stderr)
        self.assertIn("v0.2.2 first", run.stdout)
        self.assertIn("v0.2.4 first", run.stdout)

    def test_a_fresh_transition_checkout_reaches_the_next_signed_release(self):
        self.tree(installed=False)
        self.key_transition()
        shutil.rmtree(self.home)
        self.git("clone", "-q", "--branch", "v0.2.4", str(self.s / f"x/{NAME}"), str(self.home), cwd=self.s)
        (self.home / "connector.toml").write_text("x")
        self.latest("v0.2.4")
        first = self.run_()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.is_on("v0.2.4", "e", first.stdout + first.stderr)
        self.latest("v0.2.5")
        second = self.run_()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.is_on("v0.2.5", "f", second.stdout + second.stderr)

    def test_a_kill_anywhere_in_a_good_update_still_ends_on_the_new_release(self):
        def then():
            again = self.run_()
            self.assertEqual(again.returncode, 0, again.stderr)
            self.is_on("v0.2.2", "c", again.stdout)
        self.kills(then)

    def test_a_kill_anywhere_in_a_bad_update_gives_the_old_release_back_and_then_takes_a_good_one(self):
        def then():
            again = self.run_()
            self.is_on("v0.2.1", "a", again.stdout + again.stderr)
            self.then_a_good_one()
        self.kills(then, "b")

    def test_a_kill_anywhere_while_going_back_loses_nothing(self):
        up = self.step_of("docker compose up")

        def then():
            self.then_a_good_one()
        self.kills(then, "b", first=(up, "after"))

    def test_a_kill_anywhere_in_the_first_install_is_taken_up_again(self):
        def then():
            self.run_()
            self.is_on("v0.2.1", "a")
        self.kills(then, installed=False)

    def test_the_copy_of_the_data_stays_until_it_is_back(self):
        up = self.step_of("docker compose up")
        for step in ("docker compose cp before-update/data/. connector:/data/", "docker compose create *", "docker compose run *"):
            for first in (None, (up, "after")):              # in the update itself, and in the run after a killed one
                with self.subTest(fails=step, after_a_kill=bool(first)):
                    self.tree("b")
                    if first:
                        self.run_(*first)
                    run = self.run_(fail=step)
                    self.assertEqual(run.returncode, 1, run.stdout)
                    self.assertIn("v0.2.1", (self.home / "update.log").read_text().splitlines()[-1])
                    self.assertEqual((self.home / "before-update/data/people").read_text(), "person")
                    self.then_a_good_one()

    def test_a_stop_that_fails_leaves_it_running(self):
        self.tree()
        run = self.run_(fail="docker compose stop *")
        self.assertEqual(run.returncode, 1)
        self.assertIn("v0.2.1 goes on", run.stdout)
        self.assertEqual((self.s / "state").read_text().strip(), "running")
        self.run_()
        self.is_on("v0.2.2", "c")

    def test_files_changed_by_hand_are_kept_and_the_update_is_not_taken(self):
        self.tree()
        (self.home / "MARK").write_text("by hand")
        run = self.run_()
        self.assertEqual(run.returncode, 1)
        self.assertIn("changed by hand", run.stdout)
        self.assertEqual((self.home / "MARK").read_text(), "by hand")
        self.assertEqual((self.s / "state").read_text().strip(), "running")

    def test_an_untracked_release_path_is_refused_before_the_connector_stops(self):
        self.tree()
        self.latest("v0.2.3")
        self.assertEqual(self.run_().returncode, 0)
        self.is_on("v0.2.3", "d")
        source = self.s / f"x/{NAME}"
        (source / "operator-note").write_text("release file\n")
        self.git("add", "operator-note")
        self.git("commit", "-qm", "v0.2.4")
        self.git("tag", "v0.2.4")
        self.publish("v0.2.4", "e")
        self.latest("v0.2.4")
        (self.home / "operator-note").write_text("operator file\n")

        run = self.run_()

        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("untracked", run.stdout.lower())
        self.assertEqual((self.home / "operator-note").read_text(), "operator file\n")
        self.is_on("v0.2.3", "d", run.stdout + run.stderr)
        self.assertFalse((self.home / ".failed").exists())
        self.assertFalse([step for step in self.steps() if step.startswith("docker compose stop")])

    def test_every_signed_compose_image_is_fetched_before_the_connector_stops(self):
        self.tree()
        self.latest("v0.2.3")
        self.assertEqual(self.run_().returncode, 0)
        self.is_on("v0.2.3", "d")
        source = self.s / f"x/{NAME}"
        compose = source / "compose.yaml"
        compose.write_text(compose.read_text().replace("caddy:2@sha256:", "caddy:next@sha256:"))
        self.git("commit", "-qam", "v0.2.4")
        self.git("tag", "v0.2.4")
        self.publish("v0.2.4", "e")
        self.latest("v0.2.4")
        (self.s / "pull-fails").touch()

        run = self.run_()

        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("images of v0.2.4 cannot be fetched", run.stdout)
        self.is_on("v0.2.3", "d", run.stdout + run.stderr)
        self.assertFalse((self.home / ".failed").exists())
        self.assertFalse([step for step in self.steps() if step.startswith("docker compose stop")])

    def test_a_release_is_held_only_after_it_runs_and_fails_its_answer_check(self):
        self.tree("b")

        run = self.run_()

        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual((self.home / ".failed").read_text().strip(), "v0.2.2")

    def test_a_slow_local_answer_is_asked_again_before_the_release_is_held(self):
        self.tree()
        (self.s / "slow-local-answer").touch()

        run = self.run_()

        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.is_on("v0.2.2", "c", run.stdout + run.stderr)
        self.assertEqual((self.s / "local-answers").read_text().strip(), "2")
        self.assertFalse((self.home / ".failed").exists())

    def test_local_connector_checks_ignore_the_owners_proxy(self):
        self.tree()
        (self.s / "require-no-proxy").touch()

        run = self.run_()

        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.is_on("v0.2.2", "c", run.stdout + run.stderr)

    def test_an_update_leaves_an_intentionally_stopped_connector_stopped(self):
        self.tree()
        (self.s / "state").write_text("stopped\n")

        run = self.run_()

        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual((self.home / ".installed").read_text().strip(), "v0.2.2")
        self.assertEqual((self.home / "MARK").read_text(), "v0.2.2")
        self.assertEqual((self.s / "image").read_text().strip(), "c")
        self.assertEqual((self.s / "state").read_text().strip(), "stopped")
        self.assertIn("left the connector stopped", run.stdout)
        self.assertFalse((self.home / "before-update").exists())

    def test_a_stopped_connector_keeps_its_release_when_the_next_one_fails_its_check(self):
        self.tree("b")
        (self.s / "state").write_text("stopped\n")

        run = self.run_()

        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual((self.home / ".installed").read_text().strip(), "v0.2.1")
        self.assertEqual((self.home / "MARK").read_text(), "v0.2.1")
        self.assertEqual((self.s / "image").read_text().strip(), "a")
        self.assertEqual((self.s / "state").read_text().strip(), "stopped")
        self.assertEqual((self.home / ".failed").read_text().strip(), "v0.2.2")
        self.assertIn("v0.2.1 is back and stopped", run.stdout)
        self.assertFalse((self.home / "before-update").exists())

    def test_a_stopped_connector_is_restored_when_its_new_container_cannot_be_created(self):
        self.tree()
        (self.s / "state").write_text("stopped\n")
        (self.s / "fail-next-candidate-container").touch()

        run = self.run_()

        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual((self.home / ".installed").read_text().strip(), "v0.2.1")
        self.assertEqual((self.home / "MARK").read_text(), "v0.2.1")
        self.assertEqual((self.s / "image").read_text().strip(), "a")
        self.assertEqual((self.s / "state").read_text().strip(), "stopped")
        self.assertFalse((self.home / ".failed").exists())
        self.assertIn("v0.2.1 is back and stopped", run.stdout)
        self.assertFalse((self.home / "before-update").exists())

    def proxy_release(self, image):
        self.latest("v0.2.3")
        first = self.run_()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.is_on("v0.2.3", "d")
        source = self.s / f"x/{NAME}"
        proxy = source / "Caddyfile"
        old = proxy.read_text()
        proxy.write_text(old + "\n# next signed proxy configuration\n")
        new = proxy.read_text()
        self.git("commit", "-qam", "v0.2.4")
        self.git("tag", "v0.2.4")
        self.publish("v0.2.4", image)
        self.latest("v0.2.4")
        (self.s / "proxy-running").touch()
        (self.s / "proxy-file").write_text(old)
        return old, new

    def test_a_running_proxy_uses_the_new_signed_configuration(self):
        self.tree()
        _, new = self.proxy_release("e")

        run = self.run_()

        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual((self.s / "proxy-file").read_text(), new)
        self.assertEqual((self.s / "proxy-reloads").read_text().strip(), "1")

    def test_a_failed_update_restores_the_running_proxys_configuration(self):
        self.tree()
        old, _ = self.proxy_release("b")

        run = self.run_()

        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual((self.s / "proxy-file").read_text(), old)
        self.assertEqual((self.s / "proxy-reloads").read_text().strip(), "2")

    def test_a_kill_before_anything_changed_does_not_leave_it_stopped(self):
        stop = self.step_of("docker compose stop", "c")
        self.tree()
        self.run_(stop, "after")
        self.assertEqual((self.s / "state").read_text().strip(), "stopped")
        self.run_(fail="curl *latest*")                      # the release page does not answer
        self.assertEqual((self.s / "state").read_text().strip(), "running")

    def test_a_failed_update_restores_data_with_a_helper_container_present(self):
        self.tree("b")
        (self.s / "add-oneoff").touch()
        run = self.run_()
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.is_on("v0.2.1", "a", run.stdout + run.stderr)

    def test_an_interrupted_file_change_restores_the_running_connector(self):
        up = self.step_of("docker compose up", "b")
        self.tree("b")
        run = self.run_(up, "term")
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.is_on("v0.2.1", "a", run.stdout + run.stderr)
        self.assertIn("OnBootSec=", SCRIPT)

    def test_an_existing_install_without_a_marker_is_copied_before_update(self):
        for shape in ("container", "volume"):
            with self.subTest(shape=shape):
                self.tree("b", installed=False)
                (self.home / ".env").write_text("PRIVATE=kept\nIMAGE=localhost:5000/x/old@sha256:" + "a" * 64 + "\n")
                (self.home / ".env").chmod(0o640)
                if shape == "container":
                    (self.s / "image").write_text("a\n")
                    (self.s / "state").write_text("running\n")
                else:
                    (self.s / "volume-exists").write_text("yes\n")
                self.latest("v0.2.2")
                run = self.run_()
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertEqual((self.s / "volume/people").read_text(), "person")
                self.assertFalse((self.s / "volume/new-file").exists())
                self.assertEqual((self.s / "state").read_text().strip(), "running")
                self.assertIn("PRIVATE=kept", (self.home / ".env").read_text())

    def test_adopting_an_existing_connector_refuses_a_tracked_edit_before_it_stops(self):
        self.tree(installed=False)
        changed = (self.home / "update.sh").read_text() + "\n# kept by the operator\n"
        (self.home / "update.sh").write_text(changed)
        (self.home / ".env").write_text("IMAGE=localhost:5000/x/old@sha256:" + "a" * 64 + "\n")
        (self.s / "image").write_text("a\n")
        (self.s / "state").write_text("running\n")
        self.latest("v0.2.2")

        run = self.run_()

        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("changed by hand", run.stdout)
        self.assertEqual((self.home / "update.sh").read_text(), changed)
        self.assertEqual((self.s / "state").read_text().strip(), "running")
        self.assertFalse([step for step in self.steps() if step.startswith("docker compose stop")])

    def test_an_unsupported_machine_is_refused_before_the_connector_stops(self):
        self.tree()
        (self.s / "fake/uname").write_text("#!/bin/sh\necho aarch64\n")
        (self.s / "fake/uname").chmod(0o755)
        (self.s / "bin/uname").symlink_to(self.s / "step")

        run = self.run_()

        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("x86-64", run.stdout)
        self.assertEqual((self.s / "state").read_text().strip(), "running")
        self.assertFalse([step for step in self.steps() if step.startswith("docker compose stop")])
        self.assertIn("x86-64", (ROOT / "README.md").read_text())

    def test_weekly_refuses_a_folder_or_control_file_not_owned_by_root(self):
        for target in (".", "update.sh", ".git"):
            with self.subTest(target=target):
                self.tree(installed=False)
                path = self.home if target == "." else self.home / target
                os.chown(path, 12345, -1)
                try:
                    run = self.run_(args=("--weekly",))
                finally:
                    os.chown(path, 0, -1)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("owned by root", run.stdout)

    def test_a_stop_allows_an_in_flight_write_to_finish(self):
        compose = (ROOT / "compose.yaml").read_text()
        with self.subTest(path="compose service"):
            self.assertIn("stop_grace_period: 300s", compose)

        self.tree("b")
        self.run_()
        update_stops = [step for step in self.steps() if step.startswith("docker compose stop")]
        with self.subTest(path="update"):
            self.assertTrue(update_stops)
            self.assertTrue(all(" -t 300" in step for step in update_stops), update_stops)

        self.tree("b", installed=False)
        self.latest("v0.2.2")
        self.run_()
        install_stops = [step for step in self.steps() if step.startswith("docker compose stop")]
        with self.subTest(path="first install"):
            self.assertTrue(install_stops)
            self.assertTrue(all(" -t 300" in step for step in install_stops), install_stops)

    def test_an_interrupted_checkout_is_taken_up_on_the_next_run(self):
        for installed in (False, True):
            with self.subTest(installed=installed):
                self.tree(installed=installed)
                if not installed:
                    self.latest("v0.2.2")
                (self.home / ".git/index.lock").write_text("left by the interrupted update\n")

                run = self.run_()

                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.is_on("v0.2.2", "c", run.stdout + run.stderr)
                self.assertFalse((self.home / ".git/index.lock").exists())

    def test_a_hand_edit_after_an_interrupted_update_is_kept(self):
        self.tree()
        self.run_()
        checkout = next(n for n, step in enumerate(self.steps(), 1) if " checkout -q " in f" {step} ")
        self.tree()
        interrupted = self.run_(checkout, "after")
        self.assertEqual(interrupted.returncode, -9, interrupted.stdout + interrupted.stderr)
        (self.home / "MARK").write_text("kept by the operator\n")

        resumed = self.run_()

        self.assertEqual(resumed.returncode, 1, resumed.stdout + resumed.stderr)
        self.assertIn("changed by hand", resumed.stdout)
        self.assertEqual((self.home / "MARK").read_text(), "kept by the operator\n")
        self.assertEqual((self.s / "state").read_text().strip(), "stopped")
        self.assertTrue((self.home / "before-update/running").exists())
        self.assertFalse((self.home / ".failed").exists())

    def test_by_hand_install_uses_a_root_owned_control_folder(self):
        readme = (ROOT / "README.md").read_text()
        self.assertRegex(readme, rf"sudo git clone https://github\.com/[^/]+/{NAME} /opt/{NAME}")
        self.assertIn(f"cd /opt/{NAME}", readme)
        self.assertNotIn(f"&& cd {NAME}", readme)

    def test_environment_bytes_and_mode_are_preserved(self):
        self.tree()
        original = b"PRIVATE=\xff\nIMAGE=localhost:5000/x/old@sha256:" + b"a" * 64 + b"\n"
        (self.home / ".env").write_bytes(original)
        (self.home / ".env").chmod(0o640)
        run = self.run_()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        value = (self.home / ".env").read_bytes()
        self.assertIn(b"PRIVATE=\xff\n", value)
        self.assertIn(b"IMAGE=localhost:5000/x/" + NAME.encode() + b"@sha256:" + b"c" * 64, value)
        self.assertEqual((self.home / ".env").stat().st_mode & 0o777, 0o640)

    def test_an_environment_link_is_refused_without_touching_its_target(self):
        self.tree()
        target = self.home / "operator.env"
        target.write_text("PRIVATE=operator\n")
        (self.home / ".env").unlink()
        (self.home / ".env").symlink_to(target.name)
        run = self.run_()
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertTrue((self.home / ".env").is_symlink())
        self.assertEqual(target.read_text(), "PRIVATE=operator\n")
        self.assertEqual((self.s / "state").read_text().strip(), "running")

    def test_an_environment_write_failure_keeps_the_original(self):
        self.tree()
        before = (self.home / ".env").read_bytes()
        run = self.run_(fail="grep -v *", fail_code=2)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual((self.home / ".env").read_bytes(), before)
        self.assertEqual((self.s / "state").read_text().strip(), "running")

    def test_an_unhandled_failure_tells_and_restarts_the_unchanged_connector(self):
        self.tree()
        (self.home / "notify").write_text('#!/bin/sh\necho "$1" >>told\n')
        (self.home / "notify").chmod(0o755)
        run = self.run_(fail="sync *")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual((self.s / "state").read_text().strip(), "running")
        self.assertIn("stopped at line", (self.home / "told").read_text())
        self.assertIn("stopped at line", (self.home / "update.log").read_text())

    def test_notify_precedes_an_unwritable_update_log(self):
        self.tree()
        (self.home / "notify").write_text('#!/bin/sh\necho "$1" >>told\n')
        (self.home / "notify").chmod(0o755)
        (self.home / "update.log").unlink()
        (self.home / "update.log").mkdir()
        run = self.run_(fail="curl *latest*")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("latest release cannot be read", (self.home / "told").read_text())


if __name__ == "__main__":
    unittest.main()
