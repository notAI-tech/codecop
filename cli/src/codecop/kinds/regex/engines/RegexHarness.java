// CodeCop's regex harness for java.util.regex. One JSON request on stdin, JSON lines on stdout (see run_python.py).
// Runs only the pattern and strings it is given; it loads nothing from the repository. No dependency: a small JSON
// reader is below.
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.regex.*;

public class RegexHarness {
    static PrintStream out;

    static void emit(String s) { out.println(s); out.flush(); }

    static String q(String s) {
        StringBuilder b = new StringBuilder("\"");
        for (char c : s.toCharArray()) {
            if (c == '"' || c == '\\') b.append('\\').append(c);
            else if (c < 0x20) b.append(String.format("\\u%04x", (int) c));
            else b.append(c);
        }
        return b.append('"').toString();
    }

    // --- a minimal JSON reader: objects, arrays, strings, numbers, true, false, null ---
    static int p; static String t;
    static void ws() { while (p < t.length() && Character.isWhitespace(t.charAt(p))) p++; }
    static Object val() {
        ws();
        char c = t.charAt(p);
        if (c == '{') { p++; Map<String, Object> m = new HashMap<>(); ws(); if (t.charAt(p) == '}') { p++; return m; }
            while (true) { ws(); String k = (String) val(); ws(); p++; m.put(k, val()); ws(); if (t.charAt(p++) == '}') return m; } }
        if (c == '[') { p++; List<Object> l = new ArrayList<>(); ws(); if (t.charAt(p) == ']') { p++; return l; }
            while (true) { l.add(val()); ws(); if (t.charAt(p++) == ']') return l; } }
        if (c == '"') { p++; StringBuilder b = new StringBuilder();
            while (true) { char d = t.charAt(p++); if (d == '"') return b.toString();
                if (d == '\\') { char e = t.charAt(p++);
                    switch (e) { case 'n': b.append('\n'); break; case 't': b.append('\t'); break; case 'r': b.append('\r'); break;
                        case 'b': b.append('\b'); break; case 'f': b.append('\f'); break;
                        case 'u': b.append((char) Integer.parseInt(t.substring(p, p + 4), 16)); p += 4; break; default: b.append(e); }
                } else b.append(d); } }
        if (t.startsWith("true", p)) { p += 4; return Boolean.TRUE; }
        if (t.startsWith("false", p)) { p += 5; return Boolean.FALSE; }
        if (t.startsWith("null", p)) { p += 4; return null; }
        int s = p; while (p < t.length() && "+-0123456789.eE".indexOf(t.charAt(p)) >= 0) p++;
        return Double.parseDouble(t.substring(s, p));
    }

    static int flagsOf(String f) {
        int x = 0;
        for (char c : (f == null ? "" : f).toCharArray()) {
            if (c == 'i') x |= Pattern.CASE_INSENSITIVE; if (c == 'm') x |= Pattern.MULTILINE; if (c == 's') x |= Pattern.DOTALL;
            if (c == 'x') x |= Pattern.COMMENTS; if (c == 'u') x |= Pattern.UNICODE_CASE | Pattern.UNICODE_CHARACTER_CLASS;
        }
        return x;
    }

    static String spans(Matcher m) {
        StringBuilder b = new StringBuilder("[" + m.start() + "," + m.end());
        for (int g = 1; g <= Math.min(m.groupCount(), 20); g++) b.append(m.start(g) < 0 ? ",null" : ",[" + m.start(g) + "," + m.end(g) + "]");
        return b.append("]").toString();
    }

    static String run(Pattern rx, String mode, String s, int take, int[] n) {
        Matcher m = rx.matcher(s);
        switch (mode) {
            case "bool": { boolean r = m.find(); n[0] = r ? 1 : 0; return r ? "true" : "false"; }
            case "full": { boolean r = m.matches(); n[0] = r ? 1 : 0; return r ? spans(m) : "null"; }
            case "match": { boolean r = m.lookingAt(); n[0] = r ? 1 : 0; return r ? spans(m) : "null"; }
            case "search": { boolean r = m.find(); n[0] = r ? 1 : 0; return r ? spans(m) : "null"; }
            case "count": { int k = 0; while (m.find()) { k++; if (take > 0 && k >= take) break; } n[0] = k; return Integer.toString(k); }
            default: { StringBuilder b = new StringBuilder("["); int k = 0; while (m.find()) { if (k > 0) b.append(","); b.append(spans(m)); if (++k >= 50) break; } n[0] = k; return b.append("]").toString(); }
        }
    }

    @SuppressWarnings("unchecked")
    public static void main(String[] a) throws Exception {
        out = new PrintStream(new FileOutputStream(FileDescriptor.out), true, "UTF-8");
        t = new String(System.in.readAllBytes(), StandardCharsets.UTF_8); p = 0;
        Map<String, Object> req = (Map<String, Object>) val();
        String op = (String) req.get("op");
        if ("version".equals(op)) { emit("{\"engine\":\"java.util.regex\",\"version\":" + q(System.getProperty("java.version")) + "}"); return; }
        String mode = req.get("mode") == null ? "search" : (String) req.get("mode");
        int take = req.get("take") == null ? 0 : ((Double) req.get("take")).intValue();
        List<Object> inputs = req.get("inputs") == null ? new ArrayList<>() : (List<Object>) req.get("inputs");
        Pattern rx; double compileMs;
        try { long t0 = System.nanoTime(); rx = Pattern.compile((String) req.get("pattern"), flagsOf((String) req.get("flags"))); compileMs = (System.nanoTime() - t0) / 1e6; }
        catch (Exception e) { emit("{\"error\":\"compile\",\"detail\":" + q(String.valueOf(e.getMessage()).split("\n")[0]) + "}"); return; }
        int runs = req.get("runs") == null ? 3 : ((Double) req.get("runs")).intValue();
        double budget = req.get("budget_ms") == null ? 1000 : (Double) req.get("budget_ms");
        int[] n = new int[1];
        if ("time".equals(op)) {
            for (int i = 0; i < inputs.size(); i++) {
                String s = (String) inputs.get(i); StringBuilder ms = new StringBuilder(); boolean stop = false;
                for (int k = 0; k < runs; k++) {
                    long t1 = System.nanoTime();
                    try { run(rx, mode, s, take, n); }
                    catch (StackOverflowError so) { emit("{\"i\":" + i + ",\"len\":" + s.length() + ",\"error\":\"stack_overflow\",\"ms\":[" + ((System.nanoTime() - t1) / 1e6) + "]}"); emit("{\"stopped\":" + i + "}"); return; }
                    double e = (System.nanoTime() - t1) / 1e6;
                    ms.append(k > 0 ? "," : "").append(e);
                    if (e > budget) { stop = true; break; }
                }
                emit("{\"i\":" + i + ",\"len\":" + s.length() + ",\"ms\":[" + ms + "],\"n\":" + n[0] + "}");
                if (stop) { emit("{\"stopped\":" + i + "}"); return; }
            }
        } else if ("results".equals(op)) {
            StringBuilder b = new StringBuilder("{\"results\":[");
            for (int i = 0; i < inputs.size(); i++) {
                String r;
                try { r = run(rx, mode, (String) inputs.get(i), take, n); } catch (StackOverflowError so) { r = "\"stack_overflow\""; }
                b.append(i > 0 ? "," : "").append(r);
            }
            emit(b.append("]}").toString());
        } else if ("compile".equals(op)) {
            int reps = req.get("n") == null ? 200 : ((Double) req.get("n")).intValue();
            String s = inputs.isEmpty() ? "" : (String) inputs.get(0);
            StringBuilder both = new StringBuilder(), only = new StringBuilder();
            int f = flagsOf((String) req.get("flags"));
            for (int k = 0; k < Math.max(runs, 1); k++) {
                long t1 = System.nanoTime();
                for (int j = 0; j < reps; j++) run(Pattern.compile((String) req.get("pattern"), f), mode, s, take, n);
                both.append(k > 0 ? "," : "").append((System.nanoTime() - t1) / 1e6 / reps);
                t1 = System.nanoTime();
                for (int j = 0; j < reps; j++) run(rx, mode, s, take, n);
                only.append(k > 0 ? "," : "").append((System.nanoTime() - t1) / 1e6 / reps);
            }
            emit("{\"compile_ms\":" + compileMs + ",\"per_call_compiled_each_ms\":[" + both + "],\"per_call_precompiled_ms\":[" + only + "]}");
        }
    }
}
