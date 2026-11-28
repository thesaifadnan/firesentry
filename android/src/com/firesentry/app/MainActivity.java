package com.firesentry.app;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.ConnectivityManager;
import android.net.LinkAddress;
import android.net.LinkProperties;
import android.net.Network;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.webkit.CookieManager;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URL;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;

/**
 * FireSentry for Android: the rover dashboard in a full-screen WebView.
 *
 * The rover's address changes with every hotspot and phones usually cannot resolve
 * "pi.local", so the app can find the rover itself: it scans the phone's Wi-Fi network for
 * a FireSentry dashboard on port 5002. The address and the dashboard login are remembered.
 * Back (on the dashboard's first page) opens: Reload / Change rover / Exit.
 */
public class MainActivity extends Activity {
    private static final String PREFS = "firesentry";
    private static final String KEY_URL = "url";
    private static final int PORT = 5002;
    private static final int BG = 0xFF13232A, PANEL = 0xFF1B2E36, LINE = 0xFF2B444F,
            TEXT = 0xFFE6EDEF, MUTED = 0xFF8DA3AB, AMBER = 0xFFF0A532, AMBER_INK = 0xFF2A1A02;

    private final Handler ui = new Handler(Looper.getMainLooper());
    private SharedPreferences prefs;
    private WebView web;
    private FrameLayout root;
    private View setup;
    private EditText address;
    private TextView status;
    private ProgressBar spinner;
    private Button findButton;
    private volatile boolean scanning;
    private String current;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        prefs = getSharedPreferences(PREFS, MODE_PRIVATE);

        root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        web = buildWebView();
        root.addView(web, new FrameLayout.LayoutParams(-1, -1));
        setup = buildSetup();
        root.addView(setup, new FrameLayout.LayoutParams(-1, -1));
        // Android 15 draws apps edge to edge: keep the dashboard clear of the status bar,
        // the navigation bar and the keyboard.
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            int l, t, r, b;
            if (Build.VERSION.SDK_INT >= 30) {
                android.graphics.Insets i = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.ime());
                l = i.left; t = i.top; r = i.right; b = i.bottom;
            } else {
                l = insets.getSystemWindowInsetLeft(); t = insets.getSystemWindowInsetTop();
                r = insets.getSystemWindowInsetRight(); b = insets.getSystemWindowInsetBottom();
            }
            v.setPadding(l, t, r, b);
            return insets;
        });
        setContentView(root);

        String saved = prefs.getString(KEY_URL, null);
        if (saved == null) {
            showSetup(null);
            findRover();
        } else {
            open(saved);
        }
    }

    // ------------------------------------------------------------------ web view
    private WebView buildWebView() {
        WebView w = new WebView(this);
        w.setBackgroundColor(BG);
        WebSettings s = w.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setSupportZoom(false);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(w, false);
        w.setWebChromeClient(new WebChromeClient());
        w.setWebViewClient(new WebViewClient() {
            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) {
                    showSetup("Could not reach the rover at " + current + " (" + err.getDescription()
                            + "). Is it switched on and on the same Wi-Fi?");
                }
            }

            @Override
            public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
                // The page's renderer was killed (low memory) or crashed: rebuild and reload
                // instead of letting Android close the whole app.
                ui.post(() -> recreateWebView());
                return true;
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                Uri u = req.getUrl();
                Uri base = Uri.parse(current == null ? "" : current);
                if (u.getHost() != null && u.getHost().equals(base.getHost())) {
                    return false;                       // stay inside the dashboard
                }
                startActivity(new Intent(Intent.ACTION_VIEW, u));   // anything else: browser
                return true;
            }
        });
        return w;
    }

    private void recreateWebView() {
        WebView old = web;
        root.removeView(old);
        old.destroy();
        web = buildWebView();
        root.addView(web, 0, new FrameLayout.LayoutParams(-1, -1));
        if (current != null) open(current);
    }

    private void open(String base) {
        current = base;
        setup.setVisibility(View.GONE);
        web.setVisibility(View.VISIBLE);
        web.loadUrl(base + "/");
    }

    // ------------------------------------------------------------------ setup screen
    private int dp(float v) {
        return Math.round(TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics()));
    }

    private GradientDrawable box(int fill, int stroke, float radius) {
        GradientDrawable g = new GradientDrawable();
        g.setColor(fill);
        g.setCornerRadius(dp(radius));
        if (stroke != 0) g.setStroke(dp(1), stroke);
        return g;
    }

    private TextView text(String s, float sp, int color, boolean bold) {
        TextView t = new TextView(this);
        t.setText(s);
        t.setTextSize(TypedValue.COMPLEX_UNIT_SP, sp);
        t.setTextColor(color);
        if (bold) t.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        t.setLineSpacing(0, 1.15f);
        return t;
    }

    private Button button(String label, boolean primary) {
        Button b = new Button(this);
        b.setText(label);
        b.setAllCaps(false);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        b.setTextColor(primary ? AMBER_INK : TEXT);
        b.setBackground(box(primary ? AMBER : PANEL, primary ? 0 : LINE, 10));
        b.setPadding(dp(16), dp(14), dp(16), dp(14));
        return b;
    }

    private View buildSetup() {
        LinearLayout outer = new LinearLayout(this);
        outer.setOrientation(LinearLayout.VERTICAL);
        outer.setGravity(Gravity.CENTER);
        outer.setBackgroundColor(BG);
        outer.setPadding(dp(20), dp(24), dp(20), dp(24));

        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(box(PANEL, LINE, 18));
        card.setPadding(dp(24), dp(28), dp(24), dp(24));

        card.addView(text("FireSentry", 26, TEXT, true));
        TextView lede = text("Connect to your rover. The phone and the rover must be on the same Wi-Fi.", 15, MUTED, false);
        lede.setPadding(0, dp(6), 0, dp(20));
        card.addView(lede);

        card.addView(text("Rover address", 14, MUTED, false));
        address = new EditText(this);
        address.setSingleLine(true);
        address.setHint("192.168.43.20 or firesentry.xxxx.ts.net");
        address.setHintTextColor(0xFF5F7882);
        address.setTextColor(TEXT);
        address.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        address.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        address.setImeOptions(EditorInfo.IME_ACTION_GO);
        address.setBackground(box(BG, LINE, 10));
        address.setPadding(dp(14), dp(12), dp(14), dp(12));
        String saved = prefs.getString(KEY_URL, "");
        address.setText(saved.replace("https://", "").replace("http://", "").replace(":" + PORT, ""));
        address.setOnEditorActionListener((v, id, ev) -> {
            connectTyped();
            return true;
        });
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2);
        lp.topMargin = dp(6);
        lp.bottomMargin = dp(16);
        card.addView(address, lp);

        Button connect = button("Connect", true);
        connect.setOnClickListener(v -> connectTyped());
        card.addView(connect, new LinearLayout.LayoutParams(-1, -2));

        findButton = button("Find my rover on this Wi-Fi", false);
        findButton.setOnClickListener(v -> findRover());
        LinearLayout.LayoutParams fp = new LinearLayout.LayoutParams(-1, -2);
        fp.topMargin = dp(10);
        card.addView(findButton, fp);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setPadding(0, dp(16), 0, 0);
        spinner = new ProgressBar(this);
        spinner.setIndeterminate(true);
        spinner.setVisibility(View.GONE);
        row.addView(spinner, new LinearLayout.LayoutParams(dp(22), dp(22)));
        status = text("", 14, MUTED, false);
        status.setPadding(dp(10), 0, 0, 0);
        row.addView(status, new LinearLayout.LayoutParams(0, -2, 1));
        card.addView(row);

        outer.addView(card, new LinearLayout.LayoutParams(Math.min(dp(420), getResources().getDisplayMetrics().widthPixels - dp(40)), -2));
        return outer;
    }

    private void showSetup(String message) {
        ui.post(() -> {
            web.stopLoading();
            web.setVisibility(View.GONE);
            setup.setVisibility(View.VISIBLE);
            if (message != null) setStatus(message, false);
        });
    }

    private void setStatus(String msg, boolean busy) {
        ui.post(() -> {
            status.setText(msg);
            spinner.setVisibility(busy ? View.VISIBLE : View.GONE);
        });
    }

    private static String normalize(String raw) {
        String s = raw.trim();
        if (s.isEmpty()) return null;
        // internet address (Tailscale Funnel, *.ts.net) -> https on the default port;
        // a local address (IP, pi.local) -> http on port 5002
        if (!s.startsWith("http://") && !s.startsWith("https://")) {
            s = (s.contains(".ts.net") ? "https://" : "http://") + s;
        }
        while (s.endsWith("/")) s = s.substring(0, s.length() - 1);
        Uri u = Uri.parse(s);
        if (u.getHost() == null) return null;
        if (u.getPort() == -1 && "http".equals(u.getScheme())) s = s + ":" + PORT;
        return s;
    }

    private void connectTyped() {
        String base = normalize(address.getText().toString());
        if (base == null) {
            setStatus("Type the rover's address, or tap Find my rover.", false);
            return;
        }
        setStatus("Checking " + base + " ...", true);
        new Thread(() -> {
            if (isRover(base, 2500)) {
                connected(base);
            } else {
                setStatus("No FireSentry dashboard at " + base + ". Check the address and that the rover is on.", false);
            }
        }).start();
    }

    private void connected(String base) {
        prefs.edit().putString(KEY_URL, base).apply();
        ui.post(() -> {
            address.setText(base.replace("https://", "").replace("http://", "").replace(":" + PORT, ""));
            setStatus("", false);
            open(base);
        });
    }

    // ------------------------------------------------------------------ finding the rover
    /** True if base answers like a FireSentry dashboard. */
    private static boolean isRover(String base, int timeoutMs) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(base + "/login").openConnection();
            c.setConnectTimeout(timeoutMs);
            c.setReadTimeout(timeoutMs);
            c.setInstanceFollowRedirects(true);
            if (c.getResponseCode() != 200) return false;
            byte[] buf = new byte[4096];
            int n;
            StringBuilder sb = new StringBuilder();
            try (InputStream in = c.getInputStream()) {
                while ((n = in.read(buf)) > 0 && sb.length() < 16384) sb.append(new String(buf, 0, n, "UTF-8"));
            }
            return sb.indexOf("FireSentry") >= 0;
        } catch (Exception e) {
            return false;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private List<String> subnets() {
        List<String> out = new ArrayList<>();
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            for (Network n : cm.getAllNetworks()) {
                LinkProperties lp = cm.getLinkProperties(n);
                if (lp == null) continue;
                for (LinkAddress la : lp.getLinkAddresses()) {
                    InetAddress a = la.getAddress();
                    if (a instanceof Inet4Address && !a.isLoopbackAddress()) {
                        byte[] b = a.getAddress();
                        String prefix = (b[0] & 255) + "." + (b[1] & 255) + "." + (b[2] & 255) + ".";
                        if (!out.contains(prefix)) out.add(prefix);
                    }
                }
            }
        } catch (Exception ignored) {
        }
        // a phone that is itself the hotspot often is not listed: try the usual hotspot ranges too
        for (String p : new String[]{"192.168.43.", "192.168.49.", "10.42.0."}) if (!out.contains(p)) out.add(p);
        return out;
    }

    private void findRover() {
        if (scanning) return;
        scanning = true;
        findButton.setEnabled(false);
        setStatus("Looking for the rover...", true);
        new Thread(() -> {
            String found = null;
            String saved = prefs.getString(KEY_URL, null);
            for (String cand : new String[]{saved, "http://pi.local:" + PORT, "http://raspberrypi.local:" + PORT}) {
                if (cand != null && isRover(cand, 1200)) { found = cand; break; }
            }
            if (found == null) {
                for (String prefix : subnets()) {
                    setStatus("Scanning " + prefix + "x ...", true);
                    found = scan(prefix);
                    if (found != null) break;
                }
            }
            scanning = false;
            final String result = found;
            ui.post(() -> findButton.setEnabled(true));
            if (result != null) {
                setStatus("Found the rover at " + result, false);
                connected(result);
            } else {
                setStatus("Rover not found. Is it switched on and on the same Wi-Fi? You can also type its address.", false);
            }
        }).start();
    }

    /** Scan prefix.1-254 for port 5002, then confirm it is a FireSentry dashboard. */
    private static String scan(String prefix) {
        ExecutorService pool = Executors.newFixedThreadPool(48);
        AtomicReference<String> hit = new AtomicReference<>();
        for (int i = 1; i < 255; i++) {
            final String ip = prefix + i;
            pool.execute(() -> {
                if (hit.get() != null) return;
                try (Socket s = new Socket()) {
                    s.connect(new InetSocketAddress(ip, PORT), 450);
                } catch (Exception e) {
                    return;
                }
                String base = "http://" + ip + ":" + PORT;
                if (isRover(base, 1500)) hit.compareAndSet(null, base);
            });
        }
        pool.shutdown();
        try {
            pool.awaitTermination(20, TimeUnit.SECONDS);
        } catch (InterruptedException ignored) {
        }
        pool.shutdownNow();
        return hit.get();
    }

    // ------------------------------------------------------------------ lifecycle
    @Override
    public void onBackPressed() {
        if (setup.getVisibility() == View.VISIBLE) {
            if (current != null) open(current); else finish();
            return;
        }
        if (web.canGoBack()) {
            web.goBack();
            return;
        }
        new AlertDialog.Builder(this, android.R.style.Theme_Material_Dialog_Alert)
                .setTitle("FireSentry")
                .setItems(new CharSequence[]{"Reload", "Change rover", "Exit"}, (d, which) -> {
                    if (which == 0) web.reload();
                    else if (which == 1) showSetup("Current rover: " + current);
                    else finish();
                })
                .show();
    }

    @Override
    protected void onPause() {
        super.onPause();
        CookieManager.getInstance().flush();       // keep the dashboard login
        web.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
    }
}
