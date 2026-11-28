// namespaces (nested, using), enum class, static members and methods, overloading, default args
#include <cstdio>

namespace util {
namespace math {
    const double PI = 3.14159;
    int sq(int x) { return x * x; }
    double sq(double x) { return x * x; }
}
enum class Color : unsigned char { Red = 1, Green = 2, Blue = 4 };
enum Level { LOW, MID = 5, HIGH };

const char* color_name(Color c) {
    switch (c) {
        case Color::Red: return "red";
        case Color::Green: return "green";
        default: return "blue";
    }
}
}

class IdGen {
public:
    static int next_id;
    static int make() { return next_id++; }
    static constexpr int LIMIT = 3;
    int id;
    IdGen() : id(make()) {}
};
int IdGen::next_id = 100;

int area(int w, int h = 2) { return w * h; }

using util::math::sq;

struct Temp {
    static int instances;
    Temp() { instances++; }
};
int Temp::instances = 0;

int main() {
    printf("%d %.4f %.2f\n", sq(7), sq(1.5), util::math::PI);
    util::Color c = util::Color::Green;
    printf("%s %s %d\n", util::color_name(c), util::color_name(util::Color::Blue), (int)c);
    util::Level lv = util::HIGH;
    printf("level %d %d\n", lv, util::MID + 1);
    IdGen a, b, g3;
    printf("ids %d %d %d next %d limit %d\n", a.id, b.id, g3.id, IdGen::next_id, IdGen::LIMIT);
    printf("area %d %d\n", area(3), area(3, 4));
    Temp t1, t2;
    { Temp t3; }
    printf("temps %d\n", Temp::instances);
    namespace um = util::math;
    printf("%d\n", um::sq(-4));
    return 0;
}
