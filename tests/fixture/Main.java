package dev.phoneautomation.fixture;

import android.app.Activity;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.os.Bundle;
import android.text.Editable;
import android.text.TextWatcher;
import android.view.MotionEvent;
import android.view.View;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.widget.*;

public class Main extends Activity {
    private int dp(int n) { return Math.round(n * getResources().getDisplayMetrics().density); }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(12), dp(8), dp(12), dp(8));
        root.setFocusableInTouchMode(true);
        setContentView(root);

        TextView status = new TextView(this);
        status.setId(R.id.status);
        status.setText("Idle");
        root.addView(status);
        Button next = new Button(this);
        next.setId(R.id.advance);
        next.setAllCaps(false);
        next.setText("Start");
        next.setOnClickListener(new View.OnClickListener() {
            @Override public void onClick(View v) { status.setText("Ready"); }
        });
        root.addView(next);
        EditText query = new EditText(this);
        query.setId(R.id.query);
        query.setSingleLine(false);
        query.setMaxLines(3);
        root.addView(query);
        query.setImeOptions(EditorInfo.IME_ACTION_SEARCH);
        if (getIntent().getBooleanExtra("format_number", false)) {
            query.addTextChangedListener(new TextWatcher() {
                @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
                @Override public void onTextChanged(CharSequence s, int start, int before, int count) {}
                @Override public void afterTextChanged(Editable s) {
                    if ("1234".contentEquals(s)) s.insert(2, "-");
                }
            });
        }
        query.setOnEditorActionListener(new TextView.OnEditorActionListener() {
            @Override public boolean onEditorAction(TextView field, int action, android.view.KeyEvent event) {
                status.setText("Editor action " + action);
                return true;
            }
        });
        if (getIntent().getBooleanExtra("defer_editor", false)) {
            query.setVisibility(View.INVISIBLE);
            next.setOnClickListener(new View.OnClickListener() {
                @Override public void onClick(View view) {
                    status.setText("Ready");
                    query.postDelayed(new Runnable() {
                        @Override public void run() { query.setVisibility(View.VISIBLE); }
                    }, 450);
                }
            });
        }

        // Draw a word with no accessibility text. Only hitting the painted word changes status.
        View board = new View(this) {
            final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
            @Override protected void onDraw(Canvas canvas) {
                canvas.drawColor(Color.WHITE);
                paint.setColor(Color.BLACK);
                paint.setTextSize(dp(34));
                paint.setTextAlign(Paint.Align.CENTER);
                canvas.drawText("ORBIT", getWidth() / 2f, getHeight() / 2f + dp(12), paint);
            }
            @Override public boolean onTouchEvent(MotionEvent event) {
                if (event.getAction() == MotionEvent.ACTION_UP &&
                    Math.abs(event.getX() - getWidth() / 2f) < dp(60) &&
                    Math.abs(event.getY() - getHeight() / 2f) < dp(23)) {
                    performClick();
                    status.setText("Canvas pressed");
                }
                return true;
            }
            @Override public boolean performClick() { super.performClick(); return true; }
        };
        board.setId(R.id.board);
        board.setClickable(true);
        board.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_YES);
        root.addView(board, new LinearLayout.LayoutParams(-1, dp(84)));

        LinearLayout toggleRow = new LinearLayout(this);
        CheckBox toggle = new CheckBox(this);
        toggle.setId(R.id.toggle);
        toggle.setText("Enable option");
        TextView toggleCount = new TextView(this);
        toggleCount.setId(R.id.toggle_count);
        toggleCount.setText("Changes: 0");
        toggle.setOnCheckedChangeListener(new CompoundButton.OnCheckedChangeListener() {
            private int changes;
            @Override public void onCheckedChanged(CompoundButton button, boolean checked) {
                toggleCount.setText("Changes: " + (++changes));
            }
        });
        toggleRow.addView(toggle);
        toggleRow.addView(toggleCount);
        root.addView(toggleRow);

        ScrollView scroll = new ScrollView(this);
        scroll.setId(R.id.rows);
        LinearLayout rows = new LinearLayout(this);
        rows.setOrientation(LinearLayout.VERTICAL);
        for (int i = 1; i <= 60; i++) {
            TextView row = new TextView(this);
            row.setText("Row " + i);
            row.setGravity(android.view.Gravity.CENTER_VERTICAL);
            rows.addView(row, new LinearLayout.LayoutParams(-1, dp(64)));
        }
        scroll.addView(rows);
        root.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));
    }
}
