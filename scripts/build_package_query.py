"""Rebuild the bundled package-query.dex with JDK 17 and the Android SDK."""
import argparse
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


ASSETS = Path(__file__).resolve().parents[1] / "assets"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sdk", type=Path)
    parser.add_argument("--platform", default="android-35")
    parser.add_argument("--build-tools", default="35.0.0")
    options = parser.parse_args()
    platform = options.sdk.resolve() / "platforms" / options.platform / "android.jar"
    d8 = options.sdk.resolve() / "build-tools" / options.build_tools / "lib" / "d8.jar"
    for path in (platform, d8):
        if not path.is_file():
            parser.error(f"Missing SDK file: {path}")
    with TemporaryDirectory(dir=Path.cwd(), prefix="package-query-build-") as directory:
        working = Path(directory)
        classes = working / "classes"
        classes.mkdir()
        subprocess.run(["javac", "--release", "8", "-encoding", "UTF-8", "-cp", str(platform),
                        "-d", str(classes), str(ASSETS / "PackageQuery.java")], check=True)
        subprocess.run(["java", "-cp", str(d8), "com.android.tools.r8.D8", "--release", "--min-api", "23",
                        "--lib", str(platform), "--output", str(working),
                        *(str(path) for path in sorted(classes.rglob("*.class")))], check=True)
        (ASSETS / "package-query.dex").write_bytes((working / "classes.dex").read_bytes())


if __name__ == "__main__":
    main()
