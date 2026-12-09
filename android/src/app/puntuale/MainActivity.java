package app.puntuale;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.DownloadManager;
import android.content.ActivityNotFoundException;
import android.content.Context;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.ContentValues;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.text.InputType;
import android.text.TextUtils;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowInsetsController;
import android.webkit.CookieManager;
import android.webkit.DownloadListener;
import android.webkit.GeolocationPermissions;
import android.webkit.JavascriptInterface;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.Toast;

/**
 * A thin shell around your self-hosted Puntuale server. It stores only the server address;
 * trips, reminders and history all live on the server. Links outside the server open in other apps.
 */
public class MainActivity extends Activity {
    static final String ACTION_SETUP = "app.puntuale.SETUP";
    private static final String PREFS = "puntuale";
    private static final String KEY_URL = "server_url";
    private static final int REQ_LOCATION = 7;
    private static final int REQ_FILE = 8;

    private WebView web;
    private String lastUrl;
    private String geoOrigin;
    private GeolocationPermissions.Callback geoCallback;
    private ValueCallback<Uri[]> fileCallback;
    private Uri cameraUri;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        web = new WebView(this);
        setContentView(web);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setGeolocationEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setUserAgentString(s.getUserAgentString() + " PuntualeApp/" + BuildInfo.VERSION);

        web.addJavascriptInterface(new Bridge(), "PuntualeApp");
        web.setWebViewClient(new Client());
        web.setWebChromeClient(new Chrome());
        web.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent, String disposition, String mime, long length) {
                download(url, disposition, mime);
            }
        });
        applyBars(isNight());

        if (state != null && web.restoreState(state) != null) {
            return;
        }
        route(getIntent(), true);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        route(intent, false);
    }

    /** Launcher taps keep the current page; notification links and the shortcut navigate. */
    private void route(Intent intent, boolean firstStart) {
        String base = serverUrl();
        String action = intent != null ? intent.getAction() : null;
        if (ACTION_SETUP.equals(action) || base.isEmpty()) {
            if (!base.isEmpty() && firstStart) {
                load(base + "/");
            }
            askServer(base);
            return;
        }
        Uri data = intent != null ? intent.getData() : null;
        if (data != null && "puntuale".equals(data.getScheme())) {
            String frag = data.getEncodedFragment();
            load(base + "/" + (frag != null ? "#" + frag : ""));
            return;
        }
        if (firstStart) {
            load(base + "/");
        }
    }

    private void load(String url) {
        lastUrl = url;
        web.loadUrl(url);
    }

    private SharedPreferences prefs() {
        return getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    private String serverUrl() {
        String u = prefs().getString(KEY_URL, "");
        return u == null ? "" : u;
    }

    /** "myserver.tailnet.ts.net:10017" -> "https://myserver.tailnet.ts.net:10017"; null if unusable. */
    static String normalize(String raw) {
        String u = raw == null ? "" : raw.trim();
        if (u.isEmpty()) {
            return null;
        }
        if (!u.contains("://")) {
            u = "https://" + u;
        }
        Uri p = Uri.parse(u);
        String host = p.getHost();
        if (!"https".equalsIgnoreCase(p.getScheme()) || host == null || host.isEmpty()) {
            return null;
        }
        String path = p.getEncodedPath() == null ? "" : p.getEncodedPath();
        while (path.endsWith("/")) {
            path = path.substring(0, path.length() - 1);
        }
        return "https://" + p.getEncodedAuthority() + path;
    }

    private boolean isOurs(Uri u) {
        Uri base = Uri.parse(serverUrl());
        if (u == null || base.getHost() == null || u.getHost() == null) {
            return false;
        }
        return "https".equalsIgnoreCase(u.getScheme())
                && base.getHost().equalsIgnoreCase(u.getHost())
                && port(base) == port(u);
    }

    private static int port(Uri u) {
        return u.getPort() != -1 ? u.getPort() : 443;
    }

    private void askServer(final String current) {
        final EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setSingleLine(true);
        input.setHint("https://myserver.my-tailnet.ts.net:10017");
        input.setText(current);
        FrameLayout box = new FrameLayout(this);
        int pad = Math.round(20 * getResources().getDisplayMetrics().density);
        box.setPadding(pad, pad / 2, pad, 0);
        box.addView(input, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        AlertDialog.Builder b = new AlertDialog.Builder(this)
                .setTitle(R.string.server_title)
                .setMessage(R.string.server_message)
                .setView(box)
                .setCancelable(!current.isEmpty())
                .setPositiveButton(R.string.connect, new DialogInterface.OnClickListener() {
                    @Override
                    public void onClick(DialogInterface dialog, int which) {
                        String u = normalize(input.getText().toString());
                        if (u == null) {
                            Toast.makeText(MainActivity.this, R.string.server_invalid, Toast.LENGTH_LONG).show();
                            askServer(current);
                            return;
                        }
                        prefs().edit().putString(KEY_URL, u).apply();
                        web.clearHistory();
                        load(u + "/");
                    }
                });
        if (!current.isEmpty()) {
            b.setNegativeButton(android.R.string.cancel, null);
        }
        b.show();
    }

    private void openExternal(Uri u) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, u));
        } catch (ActivityNotFoundException e) {
            Toast.makeText(this, R.string.no_app, Toast.LENGTH_SHORT).show();
        }
    }

    private void download(String url, String disposition, String mime) {
        Uri u = Uri.parse(url);
        if (!isOurs(u)) {
            openExternal(u);
            return;
        }
        String name = URLUtil.guessFileName(url, disposition, mime);
        try {
            DownloadManager.Request r = new DownloadManager.Request(u);
            if (mime != null) {
                r.setMimeType(mime);
            }
            r.setTitle(name);
            r.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            r.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
            String cookies = CookieManager.getInstance().getCookie(url);
            if (cookies != null) {
                r.addRequestHeader("Cookie", cookies);
            }
            DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
            dm.enqueue(r);
            Toast.makeText(this, getString(R.string.saving, name), Toast.LENGTH_SHORT).show();
        } catch (RuntimeException e) {
            Toast.makeText(this, R.string.download_failed, Toast.LENGTH_LONG).show();
        }
    }

    private void showOffline(String why) {
        boolean dark = isNight();
        String bg = dark ? "#111218" : "#f3f4fa";
        String fg = dark ? "#e5e5ef" : "#1b1c24";
        String btn = dark ? "#bac2ff" : "#4b58d3";
        String btnFg = dark ? "#1c2678" : "#ffffff";
        String html = "<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
                + "<style>body{margin:0;font:16px system-ui,sans-serif;background:" + bg + ";color:" + fg
                + ";display:flex;min-height:100vh;align-items:center;justify-content:center;text-align:center}"
                + "main{padding:24px;max-width:340px}h1{font-size:20px}p{opacity:.75}"
                + "button{border:0;border-radius:999px;padding:12px 22px;margin:6px;font:600 15px system-ui;background:"
                + btn + ";color:" + btnFg + "}button.alt{background:transparent;color:" + btn + "}</style></head>"
                + "<body><main><h1>Can't reach your server</h1>"
                + "<p>Is Tailscale connected? Puntuale only works over your tailnet.</p>"
                + "<p style='font-size:12px'>" + TextUtils.htmlEncode(why == null ? "" : why) + "</p>"
                + "<button onclick='PuntualeApp.retry()'>Try again</button><br>"
                + "<button class='alt' onclick='PuntualeApp.changeServer()'>Change server address</button>"
                + "</main></body></html>";
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
    }

    private boolean isNight() {
        int mode = getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK;
        return mode == Configuration.UI_MODE_NIGHT_YES;
    }

    /** Match the status and navigation bars to the app's Day/Night theme. */
    private void applyBars(boolean dark) {
        int bg = dark ? Color.rgb(0x0B, 0x0D, 0x11) : Color.rgb(0xFF, 0xFF, 0xFF);
        Window w = getWindow();
        w.setStatusBarColor(bg);
        w.setNavigationBarColor(bg);
        WindowInsetsController c = w.getInsetsController();
        if (c != null) {
            int light = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                    | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
            c.setSystemBarsAppearance(dark ? 0 : light, light);
        }
        web.setBackgroundColor(bg);
    }

    private boolean hasLocation() {
        return checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
                || checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode != REQ_LOCATION || geoCallback == null) {
            return;
        }
        geoCallback.invoke(geoOrigin, hasLocation(), false);
        geoCallback = null;
        geoOrigin = null;
    }

    /** "Scan boarding pass": take a photo, or pick a screenshot or PDF. The file goes to your server only. */
    private boolean chooseFile(ValueCallback<Uri[]> callback, WebChromeClient.FileChooserParams params) {
        if (fileCallback != null) {
            fileCallback.onReceiveValue(null);
        }
        fileCallback = callback;
        Intent pick = new Intent(Intent.ACTION_GET_CONTENT);
        pick.addCategory(Intent.CATEGORY_OPENABLE);
        pick.setType("*/*");
        String[] accept = params.getAcceptTypes();
        if (accept != null && accept.length > 0 && !TextUtils.isEmpty(accept[0])) {
            pick.putExtra(Intent.EXTRA_MIME_TYPES, TextUtils.join(",", accept).split("\\s*,\\s*"));
        }
        Intent chooser = Intent.createChooser(pick, getString(R.string.choose_pass));
        cameraUri = null;
        try {
            ContentValues v = new ContentValues();
            v.put(MediaStore.Images.Media.DISPLAY_NAME, "boarding-pass-" + System.currentTimeMillis() + ".jpg");
            v.put(MediaStore.Images.Media.MIME_TYPE, "image/jpeg");
            v.put(MediaStore.Images.Media.RELATIVE_PATH, Environment.DIRECTORY_PICTURES + "/Puntuale");
            cameraUri = getContentResolver().insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, v);
            if (cameraUri != null) {
                Intent shoot = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
                shoot.putExtra(MediaStore.EXTRA_OUTPUT, cameraUri);
                shoot.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
                chooser.putExtra(Intent.EXTRA_INITIAL_INTENTS, new Intent[]{shoot});
            }
        } catch (RuntimeException e) {
            cameraUri = null;  // no camera storage: picking a file still works
        }
        try {
            startActivityForResult(chooser, REQ_FILE);
            return true;
        } catch (ActivityNotFoundException e) {
            dropCameraUri();
            fileCallback = null;
            return false;
        }
    }

    private void dropCameraUri() {
        if (cameraUri != null) {
            try {
                getContentResolver().delete(cameraUri, null, null);
            } catch (RuntimeException ignored) {
                // nothing to tidy up
            }
            cameraUri = null;
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != REQ_FILE || fileCallback == null) {
            return;
        }
        Uri[] result = null;
        if (resultCode == RESULT_OK) {
            Uri picked = data != null ? data.getData() : null;
            if (picked != null) {
                result = new Uri[]{picked};
                dropCameraUri();
            } else if (cameraUri != null) {
                result = new Uri[]{cameraUri};  // the photo just taken
                cameraUri = null;
            }
        } else {
            dropCameraUri();
        }
        fileCallback.onReceiveValue(result);
        fileCallback = null;
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
    }

    @Override
    protected void onPause() {
        web.onPause();
        super.onPause();
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    protected void onDestroy() {
        web.stopLoading();
        web.destroy();
        super.onDestroy();
    }

    private final class Client extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri u = request.getUrl();
            if (isOurs(u)) {
                return false;
            }
            openExternal(u);
            return true;
        }

        @Override
        public void onPageStarted(WebView view, String url, Bitmap favicon) {
            if (url != null && isOurs(Uri.parse(url))) {
                lastUrl = url;
            }
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            if (request.isForMainFrame()) {
                showOffline(String.valueOf(error.getDescription()));
            }
        }
    }

    private final class Chrome extends WebChromeClient {
        @Override
        public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
            return chooseFile(callback, params);
        }

        @Override
        public void onGeolocationPermissionsShowPrompt(String origin, GeolocationPermissions.Callback callback) {
            if (!isOurs(Uri.parse(origin))) {
                callback.invoke(origin, false, false);
                return;
            }
            if (hasLocation()) {
                callback.invoke(origin, true, false);
                return;
            }
            geoOrigin = origin;
            geoCallback = callback;
            requestPermissions(new String[]{
                    Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION}, REQ_LOCATION);
        }
    }

    /** Called from the web app (window.PuntualeApp). */
    public final class Bridge {
        @JavascriptInterface
        public void setTheme(final String theme) {
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    applyBars("dark".equals(theme));
                }
            });
        }

        @JavascriptInterface
        public void changeServer() {
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    askServer(serverUrl());
                }
            });
        }

        @JavascriptInterface
        public void retry() {
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    String base = serverUrl();
                    if (base.isEmpty()) {
                        askServer("");
                    } else {
                        load(lastUrl != null ? lastUrl : base + "/");
                    }
                }
            });
        }
    }
}
