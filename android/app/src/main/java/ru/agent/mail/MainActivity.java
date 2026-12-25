package ru.agent.mail;

import android.app.Activity;
import android.app.AlertDialog;
import android.os.Bundle;
import android.content.SharedPreferences;
import android.text.InputType;
import android.view.Menu;
import android.view.MenuItem;
import android.view.ViewGroup;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

/**
 * Оболочка вокруг собственного веб-интерфейса агента (mail_agent.py --web).
 *
 * Логика работы с почтой живёт на ПК и покрыта тестами, приложение даёт:
 *  * иконку на телефоне и полноэкранный вид без адресной строки браузера;
 *  * сохранённый адрес сервера (по умолчанию — Tailscale-адрес ПК);
 *  * кнопку «назад» навигацией внутри интерфейса, а не выходом из приложения.
 *
 * Намеренно без сторонних библиотек (AndroidX не нужен) — проект собирается
 * только с Android SDK, поэтому его легко собрать и в Android Studio,
 * и в GitHub Actions.
 */
public class MainActivity extends Activity {

    private static final String PREFS = "mail_agent";
    private static final String KEY_URL = "server_url";

    private WebView web;
    private SharedPreferences prefs;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        prefs = getSharedPreferences(PREFS, MODE_PRIVATE);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setLayoutParams(new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        web = new WebView(this);
        web.setLayoutParams(new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        root.addView(web);
        setContentView(root);

        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);          // интерфейс агента — SPA на JS
        settings.setDomStorageEnabled(true);          // токен хранится в localStorage
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);
        settings.setUserAgentString(settings.getUserAgentString() + " MailAgentApp/1.0");

        web.setWebViewClient(new WebViewClient());
        web.setWebChromeClient(new WebChromeClient());

        String url = prefs.getString(KEY_URL, "");
        if (url == null || url.trim().isEmpty()) {
            askServerUrl(true);
        } else {
            web.loadUrl(url);
        }
    }

    /** Диалог адреса сервера. При первом запуске закрыть его без ввода нельзя. */
    private void askServerUrl(final boolean required) {
        final EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_TEXT_VARIATION_URI);
        input.setSingleLine(true);
        input.setHint("http://100.84.12.7:8765");
        String saved = prefs.getString(KEY_URL, "");
        if (saved != null && !saved.isEmpty()) {
            input.setText(saved);
        }

        AlertDialog.Builder builder = new AlertDialog.Builder(this)
                .setTitle("Адрес агента")
                .setMessage("Введите адрес ПК с запущенным mail_agent.py --web.\n"
                        + "С телефона это адрес в Tailscale, например http://100.84.12.7:8765\n"
                        + "или https://имя.tailnet.ts.net после `tailscale serve`.")
                .setView(input)
                .setPositiveButton("Сохранить", (dialog, which) -> {
                    String text = input.getText().toString().trim();
                    if (text.isEmpty()) {
                        if (required) {
                            finish();      // без адреса приложение бесполезно
                        }
                        return;
                    }
                    if (!text.startsWith("http://") && !text.startsWith("https://")) {
                        text = "http://" + text;
                    }
                    if (text.endsWith("/")) {
                        text = text.substring(0, text.length() - 1);
                    }
                    prefs.edit().putString(KEY_URL, text).apply();
                    web.loadUrl(text);
                });

        if (!required) {
            builder.setNegativeButton("Отмена", null);
        }
        builder.show();
    }

    @Override
    public boolean onCreateOptionsMenu(Menu menu) {
        menu.add(0, 1, 0, "Сервер");
        menu.add(0, 2, 1, "Обновить");
        return true;
    }

    @Override
    public boolean onOptionsItemSelected(MenuItem item) {
        if (item.getItemId() == 1) {
            askServerUrl(false);
            return true;
        }
        if (item.getItemId() == 2) {
            web.reload();
            return true;
        }
        return super.onOptionsItemSelected(item);
    }

    @Override
    public void onBackPressed() {
        if (web != null && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        if (web != null) {
            web.destroy();
            web = null;
        }
        super.onDestroy();
    }
}
