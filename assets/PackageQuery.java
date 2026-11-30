package dev.phoneautomation.tools;

import android.content.Context;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.os.Looper;
import android.os.UserHandle;
import android.util.Base64;

import org.json.JSONArray;
import org.json.JSONObject;

import java.lang.reflect.InvocationTargetException;
import java.nio.charset.StandardCharsets;
import java.text.Normalizer;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

public final class PackageQuery {
    private static final class Launcher {
        final ApplicationInfo app;
        final Set<String> names = new TreeSet<>();

        Launcher(ApplicationInfo app) {
            this.app = app;
        }
    }

    public static void main(String[] args) {
        try {
            if (args.length < 2 || args.length > 3) {
                throw new IllegalArgumentException("Usage: PackageQuery USER launchable|name|package [BASE64_QUERY]");
            }
            int user = Integer.parseInt(args[0]);
            String mode = args[1];
            boolean listLaunchable = "launchable".equals(mode);
            boolean filtered = "name".equals(mode) || "package".equals(mode);
            if (user < 0 || !(listLaunchable || filtered) || args.length != (listLaunchable ? 2 : 3)) {
                throw new IllegalArgumentException("Invalid user or query");
            }
            String value = filtered ? new String(Base64.decode(args[2], Base64.DEFAULT), StandardCharsets.UTF_8) : "";
            byte[] result = (query(packageManager(user), mode, value).toString() + "\n").getBytes(StandardCharsets.UTF_8);
            System.out.write(result, 0, result.length);
            System.out.flush();
        } catch (Exception failure) {
            Throwable cause = failure instanceof InvocationTargetException ? failure.getCause() : failure;
            System.err.println("PackageQuery: " + cause);
            System.exit(1);
        }
    }

    private static PackageManager packageManager(int user) throws ReflectiveOperationException {
        if (Looper.getMainLooper() == null) {
            Looper.prepareMainLooper();
        }
        // app_process has no application Context. Bootstrap one from the Android runtime.
        Class<?> activityThread = Class.forName("android.app.ActivityThread");
        Object thread = activityThread.getMethod("systemMain").invoke(null);
        Context context = (Context) activityThread.getMethod("getSystemContext").invoke(thread);
        if (user != 0) {
            UserHandle handle = UserHandle.class.getConstructor(int.class).newInstance(user);
            context = (Context) Context.class.getMethod("createContextAsUser", UserHandle.class, int.class)
                    .invoke(context, handle, 0);
        }
        return context.getPackageManager();
    }

    private static Map<String, Launcher> launchers(PackageManager pm, String packageName) {
        Intent intent = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER);
        if (packageName != null) {
            intent.setPackage(packageName);
        }
        Map<String, Launcher> matches = new HashMap<>();
        for (ResolveInfo resolve : pm.queryIntentActivities(intent, 0)) {
            ActivityInfo activity = resolve.activityInfo;
            if (activity == null || !activity.exported || activity.applicationInfo == null
                    || (activity.applicationInfo.flags & ApplicationInfo.FLAG_SUSPENDED) != 0) {
                continue;
            }
            Launcher entry = matches.get(activity.packageName);
            if (entry == null) {
                entry = new Launcher(activity.applicationInfo);
                matches.put(activity.packageName, entry);
            }
            CharSequence label = resolve.loadLabel(pm);
            if (label != null && !stripLabel(label.toString()).isEmpty()) {
                entry.names.add(label.toString());
            }
        }
        return matches;
    }

    private static JSONArray query(PackageManager pm, String mode, String value) throws Exception {
        Map<String, Launcher> launchers = launchers(pm, "package".equals(mode) ? value : null);
        List<ApplicationInfo> applications;
        if ("package".equals(mode)) {
            try {
                applications = Collections.singletonList(pm.getApplicationInfo(value, 0));
            } catch (PackageManager.NameNotFoundException missing) {
                return new JSONArray();
            }
        } else if ("name".equals(mode)) {
            applications = pm.getInstalledApplications(0);
        } else {
            applications = new ArrayList<>(launchers.size());
            for (Launcher launcher : launchers.values()) {
                applications.add(launcher.app);
            }
        }

        String wanted = normalize(value);
        List<JSONObject> rows = new ArrayList<>();
        for (ApplicationInfo app : applications) {
            CharSequence label = pm.getApplicationLabel(app);
            String name = label == null || stripLabel(label.toString()).isEmpty() ? app.packageName : label.toString();
            Launcher launcher = launchers.get(app.packageName);
            Set<String> names = launcher == null ? Collections.<String>emptySet() : launcher.names;
            if ("name".equals(mode) && !matchesName(wanted, name, names)) {
                continue;
            }
            rows.add(new JSONObject()
                    .put("package", app.packageName)
                    .put("name", name)
                    .put("launchable", launcher != null)
                    .put("launcher_names", new JSONArray(names)));
        }
        Collections.sort(rows, new Comparator<JSONObject>() {
            @Override public int compare(JSONObject left, JSONObject right) {
                int order = left.optString("name").compareToIgnoreCase(right.optString("name"));
                return order == 0 ? left.optString("package").compareTo(right.optString("package")) : order;
            }
        });
        return new JSONArray(rows);
    }

    private static String normalize(String value) {
        return Normalizer.normalize(stripLabel(value), Normalizer.Form.NFC);
    }

    // Match Python str.strip(), including nonbreaking spaces and NEXT LINE.
    private static boolean isLabelSpace(int cp) {
        return Character.isWhitespace(cp) || Character.isSpaceChar(cp) || cp == 0x85;
    }

    private static String stripLabel(String value) {
        int first = 0, last = value.length();
        while (first < last && isLabelSpace(value.codePointAt(first))) {
            first += Character.charCount(value.codePointAt(first));
        }
        while (last > first && isLabelSpace(value.codePointBefore(last))) {
            last -= Character.charCount(value.codePointBefore(last));
        }
        return value.substring(first, last);
    }

    private static boolean matchesName(String wanted, String label, Set<String> launcherNames) {
        if (wanted.equalsIgnoreCase(normalize(label))) {
            return true;
        }
        for (String name : launcherNames) {
            if (wanted.equalsIgnoreCase(normalize(name))) {
                return true;
            }
        }
        return false;
    }
}
