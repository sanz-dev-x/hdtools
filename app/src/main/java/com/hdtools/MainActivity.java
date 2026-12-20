package com.hdtools;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.*;
import android.view.*;
import android.view.inputmethod.EditorInfo;
import android.webkit.*;
import android.widget.*;
import com.chaquo.python.*;
import com.chaquo.python.android.AndroidPlatform;

public class MainActivity extends Activity {
  private final Handler ui = new Handler(Looper.getMainLooper());
  private WebView web;
  private TextView out;
  private ScrollView scroll;
  private LinearLayout term;
  private PyObject boot;
  private ValueCallback<Uri[]> picker;
  private int seq = 0;

  @Override protected void onCreate(Bundle b) {
    super.onCreate(b);
    getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
    LinearLayout root = new LinearLayout(this);
    root.setOrientation(LinearLayout.VERTICAL);
    root.setFitsSystemWindows(true);
    LinearLayout tabs = new LinearLayout(this);
    tabs.addView(tab("HD Tools", false), new LinearLayout.LayoutParams(0, -2, 1));
    tabs.addView(tab("Terminal", true), new LinearLayout.LayoutParams(0, -2, 1));
    root.addView(tabs);

    web = new WebView(this);
    web.getSettings().setJavaScriptEnabled(true);
    web.getSettings().setUserAgentString(web.getSettings().getUserAgentString() + " HDToolsApp");
    web.setWebViewClient(new WebViewClient());
    web.setWebChromeClient(new WebChromeClient() {
      @Override public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
        if (picker != null) picker.onReceiveValue(null);
        picker = cb;
        startActivityForResult(p.createIntent(), 1);
        return true;
      }
    });
    root.addView(web, new LinearLayout.LayoutParams(-1, 0, 1));

    term = new LinearLayout(this);
    term.setOrientation(LinearLayout.VERTICAL);
    term.setBackgroundColor(Color.BLACK);
    out = new TextView(this);
    out.setTypeface(Typeface.MONOSPACE);
    out.setTextColor(Color.rgb(120, 230, 150));
    out.setTextSize(12);
    out.setTextIsSelectable(true);
    out.setPadding(20, 20, 20, 20);
    scroll = new ScrollView(this);
    scroll.addView(out);
    term.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));
    EditText in = new EditText(this);
    in.setHint("$ ketik perintah (stop untuk berhenti)");
    in.setSingleLine();
    in.setTypeface(Typeface.MONOSPACE);
    in.setTextColor(Color.WHITE);
    in.setHintTextColor(Color.GRAY);
    in.setImeOptions(EditorInfo.IME_ACTION_SEND);
    in.setOnEditorActionListener((v, a, e) -> {
      String c = in.getText().toString().trim();
      if (boot != null && !c.isEmpty()) { boot.callAttr("run", c); in.setText(""); }
      return true;
    });
    term.addView(in);
    term.setVisibility(View.GONE);
    root.addView(term, new LinearLayout.LayoutParams(-1, 0, 1));
    setContentView(root);

    out.setText("Menyiapkan mesin, pertama kali agak lama...\n");
    if (Build.VERSION.SDK_INT >= 23) requestPermissions(new String[]{"android.permission.WRITE_EXTERNAL_STORAGE"}, 2);
    else startEngine();
  }

  @Override public void onRequestPermissionsResult(int r, String[] p, int[] g) { startEngine(); }

  private Button tab(String name, boolean terminal) {
    Button x = new Button(this);
    x.setText(name);
    x.setOnClickListener(v -> {
      term.setVisibility(terminal ? View.VISIBLE : View.GONE);
      web.setVisibility(terminal ? View.GONE : View.VISIBLE);
    });
    return x;
  }

  private void startEngine() {
    new Thread(() -> {
      try {
        com.yausername.youtubedl_android.YoutubeDL.getInstance().init(getApplication());
        com.yausername.ffmpeg.FFmpeg.getInstance().init(getApplication());
        copyModel();
        if (!Python.isStarted()) Python.start(new AndroidPlatform(this));
        PyObject m = Python.getInstance().getModule("boot");
        int port = m.callAttr("start", getApplicationInfo().nativeLibraryDir, getNoBackupFilesDir().getAbsolutePath()).toInt();
        ui.post(() -> { boot = m; web.loadUrl("http://127.0.0.1:" + port); tick(); });
      } catch (Exception e) {
        ui.post(() -> { out.append("GAGAL: " + e + "\n"); term.setVisibility(View.VISIBLE); web.setVisibility(View.GONE); });
      }
    }).start();
  }

  private void copyModel() {
    try {
      java.io.File dir = new java.io.File(getNoBackupFilesDir(), "models");
      dir.mkdirs();
      java.io.File f = new java.io.File(dir, "realesr-general-x4v3.npz");
      if (f.exists() && f.length() > 0) return;
      java.io.File tmp = new java.io.File(dir, "model.tmp");
      try (java.io.InputStream in = getAssets().open("realesr-general-x4v3.npz");
           java.io.OutputStream o = new java.io.FileOutputStream(tmp)) {
        byte[] buf = new byte[65536];
        int n;
        while ((n = in.read(buf)) > 0) o.write(buf, 0, n);
      }
      tmp.renameTo(f);
    } catch (java.io.IOException e) {
      // dilaporkan oleh Python saat model dibutuhkan
    }
  }

  private void tick() {
    String[] r = boot.callAttr("poll", seq).toString().split("\n", 2);
    seq = Integer.parseInt(r[0]);
    if (!r[1].isEmpty()) {
      boolean bottom = out.getHeight() - scroll.getHeight() - scroll.getScrollY() < 120;
      out.append(r[1]);
      if (out.length() > 60000) out.setText(out.getText().subSequence(out.length() - 40000, out.length()));
      if (bottom) scroll.post(() -> scroll.fullScroll(View.FOCUS_DOWN));
    }
    ui.postDelayed(this::tick, 500);
  }

  @Override protected void onActivityResult(int req, int res, Intent data) {
    if (req == 1 && picker != null) {
      picker.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(res, data));
      picker = null;
    }
  }

  @Override public void onBackPressed() { moveTaskToBack(true); }
}
