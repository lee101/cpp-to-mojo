// Honesty: constructs outside the subset become counted stubs that keep their signatures;
// the program builds and runs as long as the stubs are not reached.
#include <cstdio>
#include <map>
#include <string>

struct A { int a = 1; virtual int fa() { return a; } };
struct B { int b = 2; virtual int fb() { return b; } };
struct AB : A, B { int fa() override { return 10; } };   // multiple inheritance -> stub

int count_words(const char* s) {                           // std::map -> stub
    std::map<std::string, int> m;
    m[s]++;
    return (int)m.size();
}

int down(A* p) {                                           // dynamic_cast -> stub
    AB* ab = dynamic_cast<AB*>(p);
    return ab ? 1 : 0;
}

int fib(int n) { return n < 2 ? n : fib(n - 1) + fib(n - 2); }

int use_ab() {                                            // uses a stubbed class -> stub
    AB ab;
    return ab.fa() + count_words("x") + down(&ab);
}

int main(int argc, char** argv) {
    if (argc > 5) printf("%d\n", use_ab());
    printf("fib %d\n", fib(15));
    return 0;
}
