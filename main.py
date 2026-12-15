# main.py
import os
import shutil
import threading

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)

import tvcontrol


def _devices_path():
    packaged = os.path.join(BASE_DIR, "devices.json")
    try:
        target = os.path.join(os.path.dirname(BASE_DIR), "devices.json")
        if not os.path.exists(target) and os.path.exists(packaged):
            shutil.copyfile(packaged, target)
        return target if os.path.exists(target) else packaged
    except OSError:
        return packaged


def _start_server():
    server = tvcontrol.make_server(
        host="127.0.0.1",
        port=8080,
        devices_path=_devices_path(),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _request_permissions():
    try:
        from android.permissions import request_permissions
    except ImportError:
        return
    request_permissions([
        "android.permission.INTERNET",
        "android.permission.ACCESS_NETWORK_STATE",
        "android.permission.FOREGROUND_SERVICE",
        "android.permission.FOREGROUND_SERVICE_SPECIAL_USE",
        "android.permission.POST_NOTIFICATIONS",
    ])


def _open_webview(url):
    try:
        from android.runnable import run_on_ui_thread
        from jnius import autoclass
    except ImportError:
        return

    PythonActivity = autoclass("org.kivy.android.PythonActivity")
    WebView = autoclass("android.webkit.WebView")
    WebViewClient = autoclass("android.webkit.WebViewClient")
    activity = PythonActivity.mActivity

    @run_on_ui_thread
    def _show():
        webview = WebView(activity)
        webview.getSettings().setJavaScriptEnabled(True)
        webview.getSettings().setDomStorageEnabled(True)
        webview.setWebViewClient(WebViewClient())
        activity.setContentView(webview)
        webview.loadUrl(url)

    _show()


def main():
    _start_server()
    _request_permissions()

    from kivy.app import App
    from kivy.uix.widget import Widget

    class TVRemoteApp(App):
        def build(self):
            _open_webview("http://127.0.0.1:8080/")
            return Widget()

        def on_pause(self):
            return True

    TVRemoteApp().run()


if __name__ == "__main__":
    main()
