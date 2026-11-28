// classes, constructors, member-init lists, default member initialisers, methods, const
#include <cstdio>

namespace geo {
struct Vec2 {
    float x = 0.0f;
    float y = 0.0f;
    Vec2() {}
    Vec2(float a, float b) : x(a), y(b) {}
    float dot(const Vec2& o) const { return x * o.x + y * o.y; }
    void scale(float s) { x *= s; this->y *= s; }
    float length2() const { return dot(*this); }
};

class Counter {
    int count_;
    int step_;
public:
    explicit Counter(int step) : count_(0), step_(step) {}
    void tick() { count_ += step_; }
    int value() const { return count_; }
    void add(const Counter& other) { count_ += other.count_; }
};

int clamp(int v, int lo, int hi) { return v < lo ? lo : (v > hi ? hi : v); }
double clamp(double v, double lo, double hi) { return v < lo ? lo : (v > hi ? hi : v); }
}

struct Rect {
    geo::Vec2 min, max;
    Rect(geo::Vec2 a, geo::Vec2 b) : min(a), max(b) {}
    float area() const { return (max.x - min.x) * (max.y - min.y); }
};

void bump(int& r, int by) { r += by; }
void swap_ints(int& a, int& b) { int t = a; a = b; b = t; }

int main() {
    geo::Vec2 a(3, 4), b;
    printf("%.2f %.2f\n", a.length2(), b.length2());
    a.scale(0.5f);
    printf("%.2f %.2f\n", a.x, a.y);
    geo::Counter c(3), d(5);
    for (int i = 0; i < 4; i++) c.tick();
    d.tick();
    c.add(d);
    printf("counter %d\n", c.value());
    Rect r(geo::Vec2(1, 1), geo::Vec2(4, 3));
    printf("area %.1f\n", r.area());
    int k = 10;
    bump(k, 5);
    int m = 1;
    swap_ints(k, m);
    printf("k=%d m=%d\n", k, m);
    printf("%d %.1f\n", geo::clamp(15, 0, 10), geo::clamp(-2.5, -1.0, 1.0));
    geo::Vec2 e = a;
    e.x = 100;
    printf("%.1f %.1f\n", a.x, e.x);
    return 0;
}
