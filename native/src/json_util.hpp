#pragma once

#include <charconv>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <optional>
#include <string>
#include <string_view>

namespace eh::json {

inline std::string escape(std::string_view s) {
    std::string out;
    out.reserve(s.size() + 16);
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", (unsigned)c);
                    out += buf;
                } else {
                    out.push_back((char)c);
                }
        }
    }
    return out;
}

inline std::string quote(std::string_view s) {
    return "\"" + escape(s) + "\"";
}

inline void append_utf8(std::string& out, uint32_t cp) {
    if (cp <= 0x7F) {
        out.push_back((char)cp);
    } else if (cp <= 0x7FF) {
        out.push_back((char)(0xC0 | (cp >> 6)));
        out.push_back((char)(0x80 | (cp & 0x3F)));
    } else if (cp <= 0xFFFF) {
        out.push_back((char)(0xE0 | (cp >> 12)));
        out.push_back((char)(0x80 | ((cp >> 6) & 0x3F)));
        out.push_back((char)(0x80 | (cp & 0x3F)));
    } else if (cp <= 0x10FFFF) {
        out.push_back((char)(0xF0 | (cp >> 18)));
        out.push_back((char)(0x80 | ((cp >> 12) & 0x3F)));
        out.push_back((char)(0x80 | ((cp >> 6) & 0x3F)));
        out.push_back((char)(0x80 | (cp & 0x3F)));
    }
}

inline bool parse_hex4(std::string_view s, size_t pos, uint32_t& out) {
    if (pos + 4 > s.size()) return false;
    uint32_t v = 0;
    for (size_t i = 0; i < 4; ++i) {
        char c = s[pos + i];
        v <<= 4;
        if (c >= '0' && c <= '9') v |= (uint32_t)(c - '0');
        else if (c >= 'a' && c <= 'f') v |= (uint32_t)(c - 'a' + 10);
        else if (c >= 'A' && c <= 'F') v |= (uint32_t)(c - 'A' + 10);
        else return false;
    }
    out = v;
    return true;
}

inline size_t skip_ws(std::string_view s, size_t pos) {
    while (pos < s.size() && (s[pos] == ' ' || s[pos] == '\t' || s[pos] == '\r' || s[pos] == '\n')) ++pos;
    return pos;
}

inline bool parse_json_string(std::string_view s, size_t& pos, std::string& out) {
    pos = skip_ws(s, pos);
    if (pos >= s.size() || s[pos] != '"') return false;
    ++pos;
    out.clear();
    while (pos < s.size()) {
        char c = s[pos++];
        if (c == '"') return true;
        if (c == '\\') {
            if (pos >= s.size()) return false;
            char e = s[pos++];
            switch (e) {
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'b': out.push_back('\b'); break;
                case 'f': out.push_back('\f'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                case 'u': {
                    uint32_t cp = 0;
                    if (!parse_hex4(s, pos, cp)) return false;
                    pos += 4;
                    if (cp >= 0xD800 && cp <= 0xDBFF && pos + 6 <= s.size() && s[pos] == '\\' && s[pos + 1] == 'u') {
                        uint32_t lo = 0;
                        if (parse_hex4(s, pos + 2, lo) && lo >= 0xDC00 && lo <= 0xDFFF) {
                            pos += 6;
                            cp = 0x10000 + (((cp - 0xD800) << 10) | (lo - 0xDC00));
                        }
                    }
                    append_utf8(out, cp);
                    break;
                }
                default: out.push_back(e); break;
            }
        } else {
            out.push_back(c);
        }
    }
    return false;
}

inline bool skip_value(std::string_view s, size_t& pos);

inline bool skip_compound(std::string_view s, size_t& pos, char open, char close) {
    if (pos >= s.size() || s[pos] != open) return false;
    ++pos;
    int depth = 1;
    while (pos < s.size() && depth > 0) {
        char c = s[pos];
        if (c == '"') {
            std::string dummy;
            if (!parse_json_string(s, pos, dummy)) return false;
            continue;
        }
        if (c == open) ++depth;
        else if (c == close) --depth;
        ++pos;
    }
    return depth == 0;
}

inline bool skip_value(std::string_view s, size_t& pos) {
    pos = skip_ws(s, pos);
    if (pos >= s.size()) return false;
    char c = s[pos];
    if (c == '"') {
        std::string dummy;
        return parse_json_string(s, pos, dummy);
    }
    if (c == '{') return skip_compound(s, pos, '{', '}');
    if (c == '[') return skip_compound(s, pos, '[', ']');
    size_t start = pos;
    while (pos < s.size() && s[pos] != ',' && s[pos] != '}' && s[pos] != ']' &&
           s[pos] != ' ' && s[pos] != '\t' && s[pos] != '\r' && s[pos] != '\n') {
        ++pos;
    }
    return pos > start;
}

// Finds a top-level field value slice inside a JSON object string.
inline std::optional<std::string_view> find_field_raw(std::string_view obj, std::string_view target_key) {
    size_t pos = skip_ws(obj, 0);
    if (pos >= obj.size() || obj[pos] != '{') return std::nullopt;
    ++pos;
    while (pos < obj.size()) {
        pos = skip_ws(obj, pos);
        if (pos >= obj.size() || obj[pos] == '}') return std::nullopt;
        if (obj[pos] == ',') { ++pos; continue; }
        std::string key;
        if (!parse_json_string(obj, pos, key)) return std::nullopt;
        pos = skip_ws(obj, pos);
        if (pos >= obj.size() || obj[pos] != ':') return std::nullopt;
        ++pos;
        pos = skip_ws(obj, pos);
        size_t val_start = pos;
        if (!skip_value(obj, pos)) return std::nullopt;
        if (key == target_key) {
            return obj.substr(val_start, pos - val_start);
        }
    }
    return std::nullopt;
}

inline std::optional<std::string> get_string(std::string_view obj, std::string_view key) {
    auto raw = find_field_raw(obj, key);
    if (!raw) return std::nullopt;
    size_t p = 0;
    std::string out;
    if (!parse_json_string(*raw, p, out)) return std::nullopt;
    return out;
}

inline std::optional<bool> get_bool(std::string_view obj, std::string_view key) {
    auto raw = find_field_raw(obj, key);
    if (!raw) return std::nullopt;
    if (*raw == "true") return true;
    if (*raw == "false") return false;
    return std::nullopt;
}

inline std::optional<double> get_double(std::string_view obj, std::string_view key) {
    auto raw = find_field_raw(obj, key);
    if (!raw || raw->empty()) return std::nullopt;
    std::string tmp(*raw);
    char* end = nullptr;
    double v = std::strtod(tmp.c_str(), &end);
    if (end == tmp.c_str() || !std::isfinite(v)) return std::nullopt;
    return v;
}

inline std::optional<int64_t> get_int(std::string_view obj, std::string_view key) {
    auto raw = find_field_raw(obj, key);
    if (!raw || raw->empty()) return std::nullopt;
    int64_t v = 0;
    auto res = std::from_chars(raw->data(), raw->data() + raw->size(), v);
    if (res.ec != std::errc{}) return std::nullopt;
    return v;
}

}  // namespace eh::json
