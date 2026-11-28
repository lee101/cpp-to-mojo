// templates: class templates, function templates, non-type parameters, instantiations
#include <cstdio>

template <typename T>
T max_of(T a, T b) { return a > b ? a : b; }

template <typename T>
T sum_array(const T* xs, int n) {
    T s = T();
    for (int i = 0; i < n; i++) s += xs[i];
    return s;
}

template <typename T, int N>
struct FixedStack {
    T items[N];
    int top = 0;
    bool push(T v) { if (top >= N) return false; items[top++] = v; return true; }
    T pop() { return items[--top]; }
    bool empty() const { return top == 0; }
    int capacity() const { return N; }
};

template <typename K, typename V>
struct Pair {
    K key;
    V value;
    Pair(K k, V v) : key(k), value(v) {}
    V get_or(K k, V dflt) const { return k == key ? value : dflt; }
};

template <typename T>
struct Box {
    T v;
    explicit Box(T x) : v(x) {}
    template <typename U>
    U as() const { return (U)v; }
    Box<T> twice() const { return Box<T>(v + v); }
};

int main() {
    printf("%d %.2f %c\n", max_of(3, 9), max_of(2.5, -1.0), max_of('a', 'q'));
    int xs[] = {1, 2, 3, 4};
    double ds[] = {0.5, 0.25};
    printf("%d %.2f\n", sum_array(xs, 4), sum_array(ds, 2));
    FixedStack<int, 4> st;
    for (int i = 0; i < 6; i++) if (!st.push(i * i)) printf("full at %d\n", i);
    while (!st.empty()) printf("%d ", st.pop());
    printf("cap %d\n", st.capacity());
    FixedStack<double, 2> sd;
    sd.push(1.5);
    printf("%.1f\n", sd.pop());
    Pair<int, double> p(3, 7.5);
    printf("%.1f %.1f\n", p.get_or(3, 0), p.get_or(4, -1));
    Box<int> b(21);
    printf("%.1f %d\n", b.as<double>() / 2, b.twice().v);
    return 0;
}
