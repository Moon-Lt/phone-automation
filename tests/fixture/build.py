"""Rebuild fixture.apk with Android SDK 35 and a temporary, test-only signing key."""
import argparse
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path


def build(sdk: Path):
    source = Path(__file__).resolve().parent
    tools = sdk / "build-tools" / "35.0.0"
    platform = sdk / "platforms" / "android-35" / "android.jar"
    exe = ".exe" if os.name == "nt" else ""

    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        def run(*args):
            subprocess.run(list(map(str, args)), cwd=tmp, check=True)

        # Use relative input paths for Windows build-tools in non-ASCII workspaces.
        shutil.copytree(source / "res", tmp / "res")
        for name in ("AndroidManifest.xml", "Main.java", "WebScreen.java"):
            shutil.copyfile(source / name, tmp / name)
        run(tools / f"aapt2{exe}", "compile", "--dir", "res", "-o", "res.zip")
        run(tools / f"aapt2{exe}", "link", "-o", "base.apk", "-I", platform, "--manifest",
            "AndroidManifest.xml", "--java", tmp, "res.zip")
        run("javac", "-source", "8", "-target", "8", "-bootclasspath", platform, "-d", tmp,
            "Main.java", "WebScreen.java", *tmp.rglob("R.java"))
        run("java", "-cp", tools / "lib/d8.jar", "com.android.tools.r8.D8", "--min-api", "23",
            "--lib", platform, "--output", tmp, *tmp.rglob("*.class"))
        with zipfile.ZipFile(tmp / "base.apk", "a") as apk:
            apk.write(tmp / "classes.dex", "classes.dex")
        run(tools / f"zipalign{exe}", "-f", "4", "base.apk", "aligned.apk")
        run("keytool", "-genkeypair", "-keystore", "test.p12", "-alias", "fixture", "-keyalg", "RSA",
            "-keysize", "2048", "-storepass", "test-only", "-dname", "CN=Phone Automation Fixture", "-validity", "3650")
        signer = ["java", "-jar", tools / "lib/apksigner.jar"]
        output = "fixture.apk"
        run(*signer, "sign", "--ks", "test.p12", "--ks-pass", "pass:test-only", "--v4-signing-enabled", "false",
            "--out", output, "aligned.apk")
        run(*signer, "verify", output)
        shutil.copyfile(tmp / output, source / output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sdk", type=Path)
    build(parser.parse_args().sdk.resolve())
