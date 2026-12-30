# Read a PreToolUse payload (JSON on stdin) and list what its command runs.
#
# Output, one item per line:
#   S <text>   a segment: the text of one command, from its first word
#   W <path>   a file the command writes through `>`, `>>` or `tee`
# With -v mode=command: the decoded command itself, nothing else.
# With -v shell=ps: PowerShell quoting (backtick escapes, @"..."@ strings).
#
# WHY THIS EXISTS. The guards used to read the command with a sed that stopped
# at the first double quote, so `git commit -m "x" && git push --force` looked
# like `git commit -m \`. Reading the whole string is not enough by itself:
# without knowing what is quoted, a commit message that mentions a dangerous
# command would be treated as running it.
#
# NOT SEEN, on purpose: text built from variables, and commands inside a string
# given to another program (`bash -c "..."`, `python -c "..."`). A heredoc body
# is skipped as text unless it is fed to a shell.
#
# Run with LC_ALL=C: substr() is then constant-time. POSIX awk only.

{ raw = raw (NR > 1 ? "\n" : "") $0 }

END {
    cmd = decode(raw)
    if (mode == "command") { print cmd; exit }
    scan(cmd)
}

# Split at backslashes instead of cutting the string at each one: a payload can
# hold thousands of escapes, and the hook has a few seconds.
function decode(s,    out, buf, p, n, k, c, text, q) {
    if (!match(s, /"command"[ \t\r\n]*:[ \t\r\n]*"/)) return ""
    n = split(substr(s, RSTART + RLENGTH), p, "\\")
    for (k = 1; k <= n; k++) {
        text = p[k]
        if (k > 1) {
            c = substr(text, 1, 1)
            if (c == "") {                      # an escaped backslash
                buf = buf "\\"
                k++
                text = p[k]
            } else {
                text = substr(text, 2)
                if (c == "n") buf = buf "\n"
                else if (c == "t") buf = buf "\t"
                else if (c == "u") { buf = buf unicode(substr(text, 1, 4)); text = substr(text, 5) }
                else if (c != "r" && c != "b" && c != "f") buf = buf c
            }
        }
        q = index(text, "\"")
        if (q) return out buf substr(text, 1, q - 1)
        buf = buf text
        if (length(buf) > 4000) { out = out buf; buf = "" }
    }
    return out buf
}

# Only ASCII can matter to the guards; anything else becomes `?`.
function unicode(hex,    k, v) {
    v = 0
    for (k = 1; k <= 4; k++) v = v * 16 + index("0123456789abcdef", tolower(substr(hex, k, 1))) - 1
    return (v > 0 && v < 128) ? sprintf("%c", v) : "?"
}

function add(c) { if (length(seg) < 4000) seg = seg (c == "\n" ? " " : c) }

function word_add(c) { if (inword == 0) inword = 1; word = word c }

function end_word() {
    if (inword) {
        if (want == "path") { print "W " word; want = "" }
        else if (want == "tag") { tags[++ntags] = word; want = "" }
        else {
            nwords++
            if (nwords == 1) first = word
            else if (first == "tee" && word !~ /^-/) print "W " word
        }
    }
    word = ""; inword = 0
}

function end_segment() {
    end_word()
    want = ""
    sub(/^[ \t({]+/, "", seg)
    sub(/[ \t]+$/, "", seg)
    if (seg != "") print "S " seg
    if (first ~ /^(bash|sh|zsh|dash|ssh|sudo)$/) feeds_shell = 1
    seg = ""; first = ""; nwords = 0
}

# States: "" plain, "s" single quotes, "d" double quotes. `$(` and backticks
# start a new command inside double quotes too, so the outer command is set
# aside and resumed afterwards, with `$()` standing for the inner one.
function push(st) {
    depth++
    closer[depth] = st; o_state[depth] = state; o_seg[depth] = seg
    o_word[depth] = word; o_inword[depth] = inword; o_want[depth] = want
    o_first[depth] = first; o_nwords[depth] = nwords
    state = ""; seg = ""; word = ""; inword = 0; want = ""; first = ""; nwords = 0
}

function pop() {
    end_segment()
    state = o_state[depth]; seg = o_seg[depth]
    word = o_word[depth]; inword = o_inword[depth]; want = o_want[depth]
    first = o_first[depth]; nwords = o_nwords[depth]
    depth--
}

# Position of the next newline at or after i, or n + 1.
function line_end(s, i, n) {
    while (i <= n && substr(s, i, 1) != "\n") i++
    return i
}

function resume() { add("$()"); word_add("$()") }

function scan(s,    n, i, c, d, prev, t, eol, line, body_end) {
    n = length(s); i = 1; state = ""; depth = 0; prev = ""
    while (i <= n) {
        c = substr(s, i, 1); d = substr(s, i + 1, 1)

        if (state == "s") {
            if (ansi && c == "\\") { add(c); add(d); word_add(d); i += 2; continue }
            if (c == "'") {
                if (shell == "ps" && d == "'") { add(c); word_add(c); i += 2; continue }
                state = ""; ansi = 0; add(c); i++; prev = c; continue
            }
            add(c); word_add(c); i++; continue
        }
        if (state == "d") {
            if (shell == "ps" ? c == "`" : c == "\\") { add(d); word_add(d); i += 2; continue }
            if (c == "\"") { state = ""; add(c); i++; prev = c; continue }
            if (c == "$" && d == "(") { push(")"); i += 2; prev = ""; continue }
            if (c == "`") { push("`"); i++; prev = ""; continue }
            add(c); word_add(c); i++; continue
        }

        if (shell == "ps" && c == "@" && (d == "\"" || d == "'")) {
            t = index(substr(s, i + 2), "\n" d "@")
            inword = 1
            i = t ? i + 2 + t + 2 : n + 1
            continue
        }
        if (shell == "ps" ? c == "`" : c == "\\") {
            if (d == "\n") { add(" "); end_word() } else { add(d); word_add(d) }
            i += 2; prev = d; continue
        }
        if (c == "'") { state = "s"; ansi = (prev == "$"); inword = 1; add(c); i++; continue }
        if (c == "\"") { state = "d"; inword = 1; add(c); i++; continue }
        if (c == "#" && (prev == "" || prev ~ /[ \t\n;&|(]/)) {
            i = line_end(s, i, n)
            continue
        }
        if (c == "$" && d == "(") { push(")"); i += 2; prev = ""; continue }
        if (c == "`") {
            if (depth && closer[depth] == "`") { pop(); resume(); prev = ")" }
            else { push("`"); prev = "" }
            i++; continue
        }
        if (c == ")") {
            if (depth && closer[depth] == ")") { pop(); resume() }
            else if (depth && closer[depth] == "(") pop()
            else end_segment()
            i++; prev = ")"; continue
        }
        if (c == "(") { end_segment(); push("("); i++; prev = "("; continue }

        if (c == "<" && d == "<") {
            if (substr(s, i + 2, 1) == "<") { end_word(); add("<<<"); i += 3; prev = "<"; continue }
            end_word(); add("<<"); i += 2
            if (substr(s, i, 1) == "-") i++
            want = "tag"; prev = "<"; continue
        }
        if (c == ">") {
            if (word ~ /^[0-9]+$/) { word = ""; inword = 0 }
            end_word(); add(c); i++
            if (d == ">" || d == "|") { add(d); i++ }
            if (substr(s, i, 1) == "&") { add("&"); i++; want = "" } else want = "path"
            prev = ">"; continue
        }
        if (c == "&" && d == ">") { end_word(); add(c); i++; prev = c; continue }

        if (c == "\n") {
            feeds_shell = 0
            end_segment()
            i++; prev = ""
            for (t = 1; t <= ntags; t++) {
                while (i <= n) {
                    eol = line_end(s, i, n)
                    line = substr(s, i, eol - i)
                    body_end = line; sub(/^\t+/, "", body_end)
                    if (feeds_shell || shell_before) if (body_end != tags[t]) print "S " line
                    i = eol + 1
                    if (body_end == tags[t]) break
                }
            }
            ntags = 0; shell_before = 0
            continue
        }
        if (c == ";" || c == "|" || c == "&") {
            end_segment()
            if (feeds_shell) shell_before = 1
            feeds_shell = 0
            i++; prev = c; continue
        }
        if (c == " " || c == "\t") { end_word(); add(c); i++; prev = c; continue }
        add(c); word_add(c); i++; prev = c
    }
    end_segment()
}
