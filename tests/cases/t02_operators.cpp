// operator overloading: member / free operators, subscript, call, unary, compound, stream output
#include <cstdio>
#include <iostream>

struct Vec3 {
    double x, y, z;
    Vec3() : x(0), y(0), z(0) {}
    Vec3(double a, double b, double c) : x(a), y(b), z(c) {}
    Vec3 operator+(const Vec3& o) const { return Vec3(x + o.x, y + o.y, z + o.z); }
    Vec3 operator-(const Vec3& o) const { return Vec3(x - o.x, y - o.y, z - o.z); }
    Vec3 operator*(double s) const { return Vec3(x * s, y * s, z * s); }
    Vec3 operator-() const { return Vec3(-x, -y, -z); }
    Vec3& operator+=(const Vec3& o) { x += o.x; y += o.y; z += o.z; return *this; }
    bool operator==(const Vec3& o) const { return x == o.x && y == o.y && z == o.z; }
    bool operator!=(const Vec3& o) const { return !(*this == o); }
    double& operator[](int i) { return i == 0 ? x : (i == 1 ? y : z); }
    double dot(const Vec3& o) const { return x * o.x + y * o.y + z * o.z; }
};

Vec3 operator*(double s, const Vec3& v) { return v * s; }

std::ostream& operator<<(std::ostream& os, const Vec3& v) {
    os << "(" << v.x << ", " << v.y << ", " << v.z << ")";
    return os;
}

struct Accum {
    int total;
    Accum() : total(0) {}
    int operator()(int v) { total += v; return total; }
};

struct Matrix2 {
    double m[4];
    Matrix2(double a, double b, double c, double d) { m[0] = a; m[1] = b; m[2] = c; m[3] = d; }
    Matrix2 operator*(const Matrix2& o) const {
        return Matrix2(m[0] * o.m[0] + m[1] * o.m[2], m[0] * o.m[1] + m[1] * o.m[3],
                       m[2] * o.m[0] + m[3] * o.m[2], m[2] * o.m[1] + m[3] * o.m[3]);
    }
    double det() const { return m[0] * m[3] - m[1] * m[2]; }
};

int main() {
    Vec3 a(1, 2, 3), b(4, 5, 6);
    Vec3 c = a + b * 2.0;
    Vec3 d = -c;
    d += a;
    Vec3 e = 0.5 * b;
    std::cout << c << " " << d << " " << e << std::endl;
    std::cout << (a == a) << (a != b) << " dot=" << a.dot(b) << "\n";
    a[1] = 10;
    std::cout << a[0] << " " << a[1] << " " << a[2] << '\n';
    Accum acc;
    for (int i = 1; i <= 5; i++) acc(i);
    printf("acc %d\n", acc.total);
    Matrix2 m(1, 2, 3, 4), n(0, 1, 1, 0);
    Matrix2 p = m * n;
    printf("det %.1f %.1f\n", m.det(), p.det());
    std::cout << 3.14159265 << " " << 1e10 << " " << 2.0f << " " << 100 << " " << -7L << " " << 'z' << std::endl;
    return 0;
}
