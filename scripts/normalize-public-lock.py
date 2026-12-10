#!/usr/bin/env python3
"""Replace mirror lock URLs with content-verified public PyPI artifact URLs."""

import argparse
import concurrent.futures
import hashlib
import pathlib
import tomllib
import urllib.error
import urllib.parse
import urllib.request


PRIVATE_HOSTS = (
    "packagefeed" "proxy.microsoft.io",
    "pkgs.visual" "studio.com",
    "pkgs.dev." "azure.com",
)


def is_mirror(hostname):
    return any(hostname == host or hostname.endswith("." + host) for host in PRIVATE_HOSTS)


class MirrorRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        hostname = urllib.parse.urlsplit(new_url).hostname or ""
        if not (
            is_mirror(hostname)
            or hostname.endswith((".vsassets.io", ".blob.core.windows.net", ".azureedge.net"))
        ):
            raise ValueError("Artifact redirected outside the Microsoft mirror.")
        return super().redirect_request(request, fp, code, message, headers, new_url)


def canonical_url(artifact, stream):
    sha = hashlib.sha256()
    blake = hashlib.blake2b(digest_size=32)
    size = 0
    while block := stream.read(1024 * 1024):
        sha.update(block)
        blake.update(block)
        size += len(block)
    if artifact["hash"] != "sha256:" + sha.hexdigest():
        raise ValueError("Artifact SHA-256 does not match the lockfile.")
    if artifact["size"] != size:
        raise ValueError("Artifact size does not match the lockfile.")
    filename = urllib.parse.unquote(urllib.parse.urlsplit(artifact["url"]).path.rsplit("/", 1)[-1])
    if not filename or pathlib.PurePosixPath(filename).name != filename:
        raise ValueError("Invalid artifact filename.")
    digest = blake.hexdigest()
    return (
        f"https://files.pythonhosted.org/packages/"
        f"{digest[:2]}/{digest[2:4]}/{digest[4:]}/{filename}"
    )


def normalize_artifact(artifact):
    url = urllib.parse.urlsplit(artifact["url"])
    if url.scheme != "https" or not is_mirror(url.hostname or ""):
        raise ValueError("Only HTTPS Microsoft mirror artifacts can be normalized.")
    opener = urllib.request.build_opener(MirrorRedirects())
    try:
        with opener.open(artifact["url"], timeout=90) as response:
            return artifact["url"], canonical_url(artifact, response)
    except urllib.error.URLError:
        raise ValueError("Mirror download failed; the lockfile was not changed.") from None


def normalize(path):
    original = path.read_text()
    text = original
    lock = tomllib.loads(original)
    artifacts = []
    registries = set()
    for package in lock["package"]:
        registry = package.get("source", {}).get("registry")
        if registry and registry != "https://pypi.org/simple":
            url = urllib.parse.urlsplit(registry)
            if url.scheme != "https" or not is_mirror(url.hostname or ""):
                raise ValueError("Unsupported package registry.")
            registries.add(registry)
        for artifact in ([package["sdist"]] if "sdist" in package else []) + package.get("wheels", []):
            url = urllib.parse.urlsplit(artifact["url"])
            if url.scheme == "https" and url.hostname == "files.pythonhosted.org":
                continue
            artifacts.append(artifact)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        replacements = list(executor.map(normalize_artifact, artifacts))
    for old_url, public_url in replacements:
        text = text.replace(old_url, public_url)
    for registry in registries:
        text = text.replace(f'registry = "{registry}"', 'registry = "https://pypi.org/simple"')
    if path.read_text() != original:
        raise ValueError("The lockfile changed during normalization; review it before retrying.")
    if text != original:
        path.write_text(text)
    return len(replacements)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lockfile", nargs="?", type=pathlib.Path, default=pathlib.Path("uv.lock"))
    args = parser.parse_args()
    try:
        count = normalize(args.lockfile)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    except OSError:
        raise SystemExit("Public lock normalization failed; verify mirror connectivity and artifact hashes.") from None
    print(f"Normalized {count} mirror artifacts using verified content hashes.")


if __name__ == "__main__":
    main()
