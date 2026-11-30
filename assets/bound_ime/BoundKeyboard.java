package dev.phoneautomation.boundime;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.content.res.Resources;
import android.inputmethodservice.InputMethodService;
import android.os.Build;
import android.os.SystemClock;
import android.text.InputType;
import android.util.Base64;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.ExtractedText;
import android.view.inputmethod.ExtractedTextRequest;
import android.view.inputmethod.InputConnection;
import java.nio.charset.StandardCharsets;
import java.util.UUID;

/** DUMP-protected ordered broadcasts share the main looper with input lifecycle callbacks. */
public final class BoundKeyboard extends InputMethodService {
    private static final String PREPARE = "dev.phoneautomation.boundime.PREPARE";
    private static final String COMMIT = "dev.phoneautomation.boundime.COMMIT";
    private static final String READ = "dev.phoneautomation.boundime.READ";
    private static final int MAX_UNITS = 8192;
    private boolean committed;
    private String ticket;
    private InputConnection connection;
    private EditorInfo editor;
    private long expires;

    private void invalidate() {
        ticket = null;
        connection = null;
        editor = null;
        committed = false;
    }

    private boolean matches(EditorInfo info, String pkg, String id) {
        if (info == null || pkg == null || !pkg.equals(info.packageName)) return false;
        if (id == null || id.isEmpty()) return true;
        try {
            return id.equals(getPackageManager().getResourcesForApplication(pkg).getResourceName(info.fieldId));
        } catch (PackageManager.NameNotFoundException | Resources.NotFoundException ignored) {
            return false;
        }
    }

    private static boolean privateField(EditorInfo info) {
        int cls = info.inputType & InputType.TYPE_MASK_CLASS;
        int variation = info.inputType & InputType.TYPE_MASK_VARIATION;
        return (cls == InputType.TYPE_CLASS_TEXT &&
                (variation == InputType.TYPE_TEXT_VARIATION_PASSWORD ||
                 variation == InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD ||
                 variation == InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD)) ||
                (cls == InputType.TYPE_CLASS_NUMBER && variation == InputType.TYPE_NUMBER_VARIATION_PASSWORD);
    }

    private static String snapshot(InputConnection input, EditorInfo info) {
        if (privateField(info)) return null;
        ExtractedTextRequest request = new ExtractedTextRequest();
        request.hintMaxChars = MAX_UNITS + 1;
        ExtractedText state = input.getExtractedText(request, 0);
        if (state == null || state.text == null || state.startOffset != 0 ||
                state.partialStartOffset != -1 || state.text.length() > MAX_UNITS) return null;
        String text = state.text.toString();
        int start = state.selectionStart, end = state.selectionEnd;
        if (start < 0 || end < 0 || start > text.length() || end > text.length()) return null;
        // Some editors supply a truncated extraction starting at offset zero. Read one
        // extra unit on each side to reject a missing prefix/suffix or a moving selection.
        int left = Math.min(start, end), right = Math.max(start, end);
        CharSequence before = input.getTextBeforeCursor(left + 1, 0);
        CharSequence after = input.getTextAfterCursor(text.length() - right + 1, 0);
        if (before == null || after == null || !text.substring(0, left).contentEquals(before) ||
                !text.substring(right).contentEquals(after) ||
                !StandardCharsets.UTF_8.newEncoder().canEncode(text)) return null;
        String encoded = Base64.encodeToString(text.getBytes(StandardCharsets.UTF_8), Base64.NO_WRAP);
        return start + "," + end + "," + encoded;
    }

    private final BroadcastReceiver receiver = new BroadcastReceiver() {
        @Override public void onReceive(Context context, Intent request) {
            if (!isOrderedBroadcast()) return;
            final InputConnection current = getCurrentInputConnection();
            final EditorInfo info = getCurrentInputEditorInfo();
            if (PREPARE.equals(request.getAction())) {
                invalidate();
                if (!getCurrentInputStarted() || current == null || info == null) {
                    setResult(0, "not-ready", null);
                    return;
                }
                if (!matches(info, request.getStringExtra("pkg"), request.getStringExtra("id"))) {
                    setResult(0, "target-mismatch", null);
                    return;
                }
                connection = current;
                editor = info;
                ticket = UUID.randomUUID().toString();
                expires = SystemClock.elapsedRealtime() + 10000;
                setResult(-1, ticket, null);
                return;
            }
            if (ticket == null ||
                    !ticket.equals(request.getStringExtra("ticket")) || !getCurrentInputStarted() || connection != current ||
                    editor != info || SystemClock.elapsedRealtime() > expires) {
                setResult(0, "stale", null);
                return;
            }
            if (READ.equals(request.getAction())) {
                String value = null;
                try {
                    value = snapshot(current, info);
                } catch (RuntimeException ignored) {
                    // Custom editors can decline either extraction or surrounding text.
                }
                if (value == null) setResult(0, "unavailable", null);
                else setResult(-1, value, null);
                return;
            }
            if (!COMMIT.equals(request.getAction()) || committed) {
                setResult(0, "stale", null);
                return;
            }
            // Consume write permission before dispatch; READ can still confirm this connection.
            committed = true;
            final InputConnection original = connection;
            final String encoded = request.getStringExtra("text");
            final int code = request.getIntExtra("code", -1);
            if ((encoded == null) == (code < 0) || (encoded == null && (code < 2 || code > 7))) {
                setResult(0, "invalid", null);
                return;
            }
            try {
                boolean accepted = encoded != null
                    ? original.commitText(new String(Base64.decode(encoded, Base64.NO_WRAP), StandardCharsets.UTF_8), 1)
                    : original.performEditorAction(code);
                setResult(accepted ? -1 : 0, accepted ? "accepted" : "unconfirmed", null);
            } catch (RuntimeException error) {
                setResult(0, "unconfirmed", null);
            }
        }
    };

    @Override public void onCreate() {
        super.onCreate();
        IntentFilter filter = new IntentFilter(PREPARE);
        filter.addAction(COMMIT);
        filter.addAction(READ);
        if (Build.VERSION.SDK_INT >= 33)
            registerReceiver(receiver, filter, android.Manifest.permission.DUMP, null, Context.RECEIVER_EXPORTED);
        else
            registerReceiver(receiver, filter, android.Manifest.permission.DUMP, null);
    }
    @Override public void onStartInput(EditorInfo attribute, boolean restarting) {
        invalidate();
        super.onStartInput(attribute, restarting);
    }
    @Override public void onFinishInput() {
        invalidate();
        super.onFinishInput();
    }
    @Override public void onUnbindInput() {
        invalidate();
        super.onUnbindInput();
    }
    @Override public void onDestroy() {
        invalidate();
        unregisterReceiver(receiver);
        super.onDestroy();
    }
}
