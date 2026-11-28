// references: T& params, const T&, reference returns (getters, operator[]), reference locals
#include <cstdio>

struct Grid {
    int cells[16];
    int w, h;
    Grid(int w_, int h_) : w(w_), h(h_) { for (int i = 0; i < 16; i++) cells[i] = 0; }
    int& at(int x, int y) { return cells[y * w + x]; }
    int get(int x, int y) const { return cells[y * w + x]; }
};

struct Account {
    double balance;
    int ops;
    Account() : balance(0), ops(0) {}
    double& bal() { return balance; }
    const double& cbal() const { return balance; }
    Account& deposit(double v) { balance += v; ops++; return *this; }
};

void minmax(const int* xs, int n, int& lo, int& hi) {
    lo = hi = xs[0];
    for (int i = 1; i < n; i++) {
        if (xs[i] < lo) lo = xs[i];
        if (xs[i] > hi) hi = xs[i];
    }
}

int& pick(int& a, int& b, bool first) { if (first) return a; return b; }

void normalize(Account& acc) { if (acc.balance < 0) acc.balance = 0; }

double total(const Account& a, const Account& b) { return a.balance + b.balance; }

int main() {
    Grid g(4, 4);
    g.at(1, 2) = 7;
    g.at(3, 3) += 5;
    int& r = g.at(0, 0);
    r = 9;
    r++;
    printf("%d %d %d\n", g.get(1, 2), g.get(3, 3), g.get(0, 0));
    Account a, b;
    a.deposit(10).deposit(5.5);
    a.bal() *= 2;
    b.bal() = -3;
    normalize(b);
    printf("%.2f %d %.2f %.2f\n", a.cbal(), a.ops, b.balance, total(a, b));
    int xs[] = {5, -2, 9, 3};
    int lo, hi;
    minmax(xs, 4, lo, hi);
    printf("lo=%d hi=%d\n", lo, hi);
    int p = 1, q = 2;
    pick(p, q, false) = 20;
    pick(p, q, true) += 10;
    printf("p=%d q=%d\n", p, q);
    const int& cr = q;
    printf("cr=%d\n", cr + 1);
    return 0;
}
