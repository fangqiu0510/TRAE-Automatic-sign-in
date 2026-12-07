#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub 同步工具：直连失败时自动切换镜像（拉取）或 API（推送）。

用法：
  python git_sync.py status   # 查看本地/远程 HEAD
  python git_sync.py pull     # 直连 fetch 失败则用镜像，再 ff-only 合并
  python git_sync.py push     # 直连 push 失败则用 API 推送，全程 SHA 校验

API 推送安全性：逐个提交上传 blob/tree/commit 并校验 SHA 与本地完全一致，
全部通过后才更新远程 main 引用；任何一步不一致都会中止，不会改写远程历史。
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.request

os.environ.setdefault("GCM_INTERACTIVE", "Never")
os.environ.setdefault("GIT_TERMINAL_PROMPT", "0")


class Sync:
    def __init__(self, repo_dir, repo, mirror):
        self.dir = repo_dir
        self.repo = repo
        self.mirror = mirror.rstrip("/") + "/"
        self.api = "https://api.github.com/repos/" + repo
        self._token = None

    # ---------- git ----------
    def git(self, *args):
        p = subprocess.run(["git"] + list(args), cwd=self.dir,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode, p.stdout.decode("utf-8", "replace")

    def git_ok(self, *args):
        code, out = self.git(*args)
        if code != 0:
            raise RuntimeError("git %s 失败：%s" % (" ".join(args), out))
        return out.strip()

    def git_bytes(self, *args):
        return subprocess.check_output(["git"] + list(args), cwd=self.dir)

    # ---------- GitHub API ----------
    @property
    def token(self):
        if self._token:
            return self._token
        self._token = os.environ.get("GITHUB_TOKEN")
        if not self._token:
            p = subprocess.run(["git", "credential", "fill"], cwd=self.dir,
                               input=b"protocol=https\nhost=github.com\n\n",
                               stdout=subprocess.PIPE)
            for line in p.stdout.decode("utf-8", "replace").splitlines():
                if line.startswith("password="):
                    self._token = line[len("password="):].strip()
        if not self._token:
            raise RuntimeError("未找到 GitHub 凭据，请先完成 OAuth 授权或设置 GITHUB_TOKEN")
        return self._token

    def api_call(self, method, path, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.api + path, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token,
            "User-Agent": "git-sync",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        return json.loads(urllib.request.urlopen(req, timeout=40).read().decode("utf-8"))

    def remote_head(self):
        return self.api_call("GET", "/commits?per_page=1")[0]["sha"]

    # ---------- 命令 ----------
    def status(self):
        local = self.git_ok("rev-parse", "HEAD")
        _, upstream = self.git("rev-parse", "origin/main")
        remote = self.remote_head()
        print("local  =", local)
        print("origin =", upstream.strip())
        print("remote =", remote)
        print("in_sync=", local == remote)
        return 0

    def pull(self):
        for i in range(2):
            code, out = self.git("fetch", "origin")
            if code == 0:
                break
            print("直连 fetch 失败（第 %d 次）" % (i + 1))
        else:
            url = self.mirror + "https://github.com/%s.git" % self.repo
            print("改用镜像 fetch：", url)
            self.git_ok("fetch", url, "main:refs/remotes/origin/main")
        print(self.git_ok("merge", "--ff-only", "origin/main"))
        print("PULL_OK", self.git_ok("rev-parse", "HEAD"))
        return 0

    def push(self):
        for i in range(2):
            code, out = self.git("push", "origin", "main")
            if code == 0:
                print("PUSH_OK（直连）")
                return 0
            print("直连 push 失败（第 %d 次）" % (i + 1))
        print("改用 API 推送")
        return self.push_via_api()

    def push_via_api(self):
        local = self.git_ok("rev-parse", "HEAD")
        remote = self.remote_head()
        if local == remote:
            print("远程已是最新")
            return 0
        code, out = self.git("rev-list", "--reverse", remote + "..HEAD")
        if code != 0:
            raise RuntimeError("远程提交不在本地历史中，请先执行 pull")
        commits = [c for c in out.splitlines() if c.strip()]
        print("待推送提交数：", len(commits))
        for c in commits:
            self.push_commit(c)
        self.api_call("PATCH", "/git/refs/heads/main", {"sha": local, "force": False})
        self.git_ok("update-ref", "refs/remotes/origin/main", local)
        print("PUSH_OK（API）", local)
        return 0

    def push_commit(self, c):
        parents = self.git_ok("show", "-s", "--format=%P", c).split()
        if len(parents) != 1:
            raise RuntimeError("暂不支持合并提交：%s" % c)
        parent = parents[0]
        tree = self.git_ok("rev-parse", c + "^{tree}")
        base_tree = self.git_ok("rev-parse", parent + "^{tree}")
        entries = []
        for line in self.git_ok("diff-tree", "--no-commit-id", "--name-status", "-r", c).splitlines():
            parts = line.split("\t")
            status, path = parts[0], parts[-1]
            if status.startswith("D"):
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
                continue
            if status.startswith("R"):
                old = parts[1]
                entries.append({"path": old, "mode": "100644", "type": "blob", "sha": None})
            meta = self.git_ok("ls-tree", c, "--", path).split()[0:3]
            mode, _type, blob_sha = meta[0], meta[1], meta[2]
            data = self.git_bytes("cat-file", "blob", c + ":" + path)
            resp = self.api_call("POST", "/git/blobs",
                                 {"content": base64.b64encode(data).decode(), "encoding": "base64"})
            if resp["sha"] != blob_sha:
                raise RuntimeError("blob 校验失败：%s" % path)
            entries.append({"path": path, "mode": mode, "type": "blob", "sha": blob_sha})
        new_tree = self.api_call("POST", "/git/trees", {"base_tree": base_tree, "tree": entries})
        if new_tree["sha"] != tree:
            raise RuntimeError("tree 校验失败：%s" % c)
        message = self.git_bytes("cat-file", "commit", c).split(b"\n\n", 1)[1].decode("utf-8")
        fmt = lambda f: self.git_bytes("show", "-s", "--format=" + f, c).decode("utf-8").strip()
        commit = self.api_call("POST", "/git/commits", {
            "message": message, "tree": tree, "parents": [parent],
            "author": {"name": fmt("%an"), "email": fmt("%ae"), "date": fmt("%aI")},
            "committer": {"name": fmt("%cn"), "email": fmt("%ce"), "date": fmt("%cI")},
        })
        if commit["sha"] != c:
            raise RuntimeError("commit 校验失败：%s != %s" % (commit["sha"], c))
        print("已上传提交", c[:7])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["status", "pull", "push"])
    ap.add_argument("--repo-dir", default=os.getcwd())
    ap.add_argument("--repo", default="")
    ap.add_argument("--mirror", default="https://gh-proxy.com/")
    args = ap.parse_args()
    repo = args.repo
    if not repo:
        probe = Sync(args.repo_dir, "x/x", args.mirror)
        url = probe.git_ok("remote", "get-url", "origin")
        repo = url.split("github.com/")[-1].replace(".git", "").strip("/")
    s = Sync(args.repo_dir, repo, args.mirror)
    return getattr(s, args.command)()


if __name__ == "__main__":
    sys.exit(main())
