// exceptions: throw / try / catch by type, std exceptions, int, custom classes, rethrow
#include <cstdio>
#include <stdexcept>

struct ParseError {
    int line;
    int code;
    ParseError(int l, int c) : line(l), code(c) {}
};

int checked_div(int a, int b) {
    if (b == 0) throw std::invalid_argument("division by zero");
    return a / b;
}

int parse_digit(char c, int line) {
    if (c < '0' || c > '9') throw ParseError(line, (int)c);
    return c - '0';
}

int risky(int x) {
    if (x > 100) throw 42;
    if (x < 0) throw std::runtime_error("negative");
    return x * 2;
}

int guarded(int x) {
    try {
        return risky(x);
    } catch (int code) {
        printf("int caught %d\n", code);
        return -code;
    }
}

int rethrower(int x) {
    try {
        return checked_div(10, x);
    } catch (const std::exception& e) {
        printf("rethrowing: %s\n", e.what());
        throw;
    }
}

int main() {
    printf("%d\n", checked_div(9, 3));
    try {
        checked_div(1, 0);
        printf("not reached\n");
    } catch (const std::invalid_argument& e) {
        printf("invalid_argument: %s\n", e.what());
    }
    try {
        parse_digit('7', 1);
        parse_digit('x', 2);
    } catch (const ParseError& pe) {
        printf("parse error line %d code %d\n", pe.line, pe.code);
    }
    printf("%d %d\n", guarded(5), guarded(500));
    try {
        guarded(-1);
    } catch (const std::runtime_error& e) {
        printf("runtime_error: %s\n", e.what());
    }
    try {
        rethrower(0);
    } catch (std::logic_error& e) {
        printf("outer: %s\n", e.what());
    }
    int caught = 0;
    for (int i = -1; i < 3; i++) {
        try {
            if (i % 2 == 0) throw std::out_of_range("even");
            caught += 10;
        } catch (...) {
            caught += 1;
        }
    }
    printf("caught %d\n", caught);
    return 0;
}
