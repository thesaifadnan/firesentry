#!/usr/bin/env bash
# Build the FireSentry Android app (no Gradle): aapt2 -> javac -> d8 -> zipalign -> apksigner.
#   bash android/build.sh        -> android/build/FireSentry.apk  (and a copy in web/ for download)
set -euo pipefail
cd "$(dirname "$0")"
SDK="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
PLATFORM="$SDK/platforms/android-35/android.jar"
BT="$SDK/build-tools/$(ls "$SDK/build-tools" | grep -E '^35' | tail -1)"
JAVA_HOME="${JAVA_HOME:-/Applications/Android Studio.app/Contents/jbr/Contents/Home}"
OUT=build
rm -rf "$OUT" && mkdir -p "$OUT/res" "$OUT/gen" "$OUT/classes"

"$BT/aapt2" compile --dir res -o "$OUT/res"
"$BT/aapt2" link -o "$OUT/base.apk" -I "$PLATFORM" --manifest AndroidManifest.xml \
  --java "$OUT/gen" --min-sdk-version 26 --target-sdk-version 35 "$OUT"/res/*.flat
"$JAVA_HOME/bin/javac" -source 11 -target 11 -encoding UTF-8 -Xlint:-options \
  -classpath "$PLATFORM" -d "$OUT/classes" $(find src "$OUT/gen" -name '*.java')
"$BT/d8" --release --min-api 26 --lib "$PLATFORM" --output "$OUT" $(find "$OUT/classes" -name '*.class')
cp "$OUT/base.apk" "$OUT/unsigned.apk"
(cd "$OUT" && zip -q -j unsigned.apk classes.dex)
"$BT/zipalign" -f -p 4 "$OUT/unsigned.apk" "$OUT/aligned.apk"

KS=keystore.jks                     # local signing key, created once (keep it to allow updates)
if [ ! -f "$KS" ]; then
  "$JAVA_HOME/bin/keytool" -genkeypair -keystore "$KS" -storepass firesentry -keypass firesentry \
    -alias firesentry -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=FireSentry" >/dev/null 2>&1
fi
"$BT/apksigner" sign --ks "$KS" --ks-pass pass:firesentry --key-pass pass:firesentry \
  --out "$OUT/FireSentry.apk" "$OUT/aligned.apk"
"$BT/apksigner" verify "$OUT/FireSentry.apk"
cp "$OUT/FireSentry.apk" ../web/FireSentry.apk
ls -la "$OUT/FireSentry.apk"
