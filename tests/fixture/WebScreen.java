package dev.phoneautomation.fixture;

import android.app.Activity;
import android.os.Bundle;
import android.webkit.WebView;

public class WebScreen extends Activity {
    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        WebView web = new WebView(this);
        setContentView(web);
        web.loadDataWithBaseURL(null, "<meta name='viewport' content='width=device-width'>" +
            "<h1>Web fixture</h1><details><summary>Show details</summary>" +
            "<p>Web content opened</p></details>", "text/html", "UTF-8", null);
    }
}
