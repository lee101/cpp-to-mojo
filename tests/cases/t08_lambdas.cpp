// lambdas: non-capturing, by-value, by-reference, mutable, std::sort comparators, this-capture
#include <algorithm>
#include <cstdio>
#include <vector>

struct Scaler {
    int factor;
    Scaler(int f) : factor(f) {}
    int apply_all(std::vector<int>& v) {
        int changed = 0;
        auto scale = [this, &changed](int x) { changed++; return x * factor; };
        for (size_t i = 0; i < v.size(); i++) v[i] = scale(v[i]);
        return changed;
    }
};

template <typename F>
int apply_twice(F f, int x) { return f(f(x)); }

int main() {
    auto sq = [](int x) { return x * x; };
    printf("%d %d\n", sq(5), sq(-3));
    int base = 10;
    auto add_base = [base](int x) { return x + base; };
    base = 100;
    printf("%d\n", add_base(1));
    int counter = 0;
    auto inc = [&counter](int by) { counter += by; };
    inc(2); inc(3);
    printf("counter %d\n", counter);
    auto gen = [n = 0]() mutable { return ++n; };
    int total = 0;
    int k = 3;
    auto mul = [&](int x) { return x * k + counter; };
    printf("mul %d\n", mul(4));
    std::vector<int> v = {5, 1, 4, 2, 3};
    std::sort(v.begin(), v.end(), [](int a, int b) { return a > b; });
    for (int x : v) printf("%d ", x);
    printf("\n");
    Scaler s(3);
    int ch = s.apply_all(v);
    printf("changed %d first %d\n", ch, v[0]);
    printf("twice %d\n", apply_twice(sq, 3));
    printf("twice %d\n", apply_twice([k](int x) { return x + k; }, 1));
    auto pick = [](int a, int b, bool big) -> int { if (big) return a > b ? a : b; return a < b ? a : b; };
    printf("%d %d\n", pick(3, 8, true), pick(3, 8, false));
    (void)gen; (void)total;
    return 0;
}
