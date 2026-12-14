"""Build the temporary field-bound IME using JDK 17 and Android SDK 35."""
import argparse
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path


def build(sdk: Path, output: Path):
    source = Path(__file__).resolve().parents[1] / "assets" / "bound_ime"
    tools = sdk / "build-tools" / "35.0.0"
    platform = sdk / "platforms" / "android-35" / "android.jar"
    exe = ".exe" if os.name == "nt" else ""
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        def run(*cmd):
            subprocess.run(list(map(str, cmd)), cwd=work, check=True)
        shutil.copytree(source / "res", work / "res")
        for name in ("AndroidManifest.xml", "BoundKeyboard.java"):
            shutil.copyfile(source / name, work / name)
        # aapt2 on Windows handles a relative platform path even in a Unicode workspace.
        shutil.copyfile(platform, work / "android.jar")
        run(tools / ("aapt2" + exe), "compile", "--dir", "res", "-o", "res.zip")
        run(tools / ("aapt2" + exe), "link", "-o", "base.apk", "-I", "android.jar",
            "--manifest", "AndroidManifest.xml", "res.zip")
        run("javac", "-source", "8", "-target", "8", "-bootclasspath", "android.jar",
            "-d", ".", "BoundKeyboard.java")
        run("java", "-cp", tools / "lib/d8.jar", "com.android.tools.r8.D8", "--min-api", "23",
            "--lib", "android.jar", "--output", ".", *[p.relative_to(work) for p in work.rglob("*.class")])
        with zipfile.ZipFile(work / "base.apk", "a") as archive:
            archive.write(work / "classes.dex", "classes.dex")
        run(tools / ("zipalign" + exe), "-f", "4", "base.apk", "aligned.apk")
        run("keytool", "-genkeypair", "-keystore", "build.p12", "-alias", "helper", "-keyalg", "RSA",
            "-keysize", "2048", "-storepass", "build-only", "-dname", "CN=Phone Automation Field Input", "-validity", "3650")
        signer = ["java", "-jar", tools / "lib/apksigner.jar"]
        run(*signer, "sign", "--ks", "build.p12", "--ks-pass", "pass:build-only", "--v4-signing-enabled",
            "false", "--out", "signed.apk", "aligned.apk")
        run(*signer, "verify", "signed.apk")
        shutil.copyfile(work / "signed.apk", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sdk", type=Path)
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1] / "assets" / "bound-input.apk")
    args = parser.parse_args()
    build(args.sdk.resolve(), args.output.resolve())
