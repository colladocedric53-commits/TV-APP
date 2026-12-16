# buildozer.spec
[app]

title = TV Remote

package.name = tvremote
package.domain = com.bench
package.version = 0.1

source.include_exts = py,json,html

requirements = python3,kivy,websockets==12.0

android.permissions = INTERNET, ACCESS_NETWORK_STATE, FOREGROUND_SERVICE, FOREGROUND_SERVICE_SPECIAL_USE, POST_NOTIFICATIONS

android.api = 33
android.minapi = 24
android.ndk_api = 24

android.archs = arm64-v8a, armeabi-v7a

android.accept_sdk_license = True

p4a.branch = v2024.01.21
p4a.extra_args = --extra-manifest-application-arguments 'android:usesCleartextTraffic="true"'

#
# Buildozer run as: buildozer android debug
# APK output: bin/*.apk
#

[buildozer]

log_level = 2

warn_on_root = 1
