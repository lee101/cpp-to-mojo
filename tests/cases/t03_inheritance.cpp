// single inheritance (embedding), virtual methods (vtables), pure virtual, virtual destructor
#include <cstdio>

struct Named {
    int id;
    Named(int i) : id(i) {}
    int getId() const { return id; }
};

struct Point : Named {
    int x, y;
    Point(int i, int a, int b) : Named(i), x(a), y(b) {}
    int sum() const { return x + y + getId(); }
};

class Shape {
public:
    Shape(const char* n) : name(n) {}
    virtual ~Shape() { printf("~Shape %s\n", name); }
    virtual double area() const = 0;
    virtual double perimeter() const { return 0; }
    virtual void grow(double f) { scale *= f; }
    const char* getName() const { return name; }
    double describe() const { return area() * scale; }
protected:
    const char* name;
    double scale = 1.0;
};

class Circle : public Shape {
    double r;
public:
    Circle(double radius) : Shape("circle"), r(radius) {}
    ~Circle() override { printf("~Circle\n"); }
    double area() const override { return 3.0 * r * r; }
    double perimeter() const override { return 6.0 * r; }
};

class Rect : public Shape {
protected:
    double w, h;
public:
    Rect(double a, double b) : Shape("rect"), w(a), h(b) {}
    double area() const override { return w * h; }
    double perimeter() const override { return 2 * (w + h); }
    void grow(double f) override { w *= f; h *= f; Shape::grow(f); }
};

class Square : public Rect {
public:
    Square(double s) : Rect(s, s) { name = "square"; }
    double area() const override { return Rect::area() + 0.5; }
};

double total_area(Shape** shapes, int n) {
    double t = 0;
    for (int i = 0; i < n; i++) t += shapes[i]->area();
    return t;
}

void grow_all(Shape& s) { s.grow(2.0); }

int main() {
    Point p(7, 1, 2);
    printf("point %d %d\n", p.sum(), p.getId());
    Shape* shapes[3];
    shapes[0] = new Circle(1.0);
    shapes[1] = new Rect(2.0, 3.0);
    shapes[2] = new Square(2.0);
    printf("total %.2f\n", total_area(shapes, 3));
    for (int i = 0; i < 3; i++) {
        printf("%s area=%.2f per=%.2f desc=%.2f\n", shapes[i]->getName(), shapes[i]->area(), shapes[i]->perimeter(), shapes[i]->describe());
    }
    grow_all(*shapes[1]);
    printf("grown %.2f %.2f\n", shapes[1]->area(), shapes[1]->describe());
    Square sq(3.0);
    grow_all(sq);
    printf("sq %.2f %s\n", sq.area(), sq.getName());
    for (int i = 0; i < 3; i++) delete shapes[i];
    printf("end\n");
    return 0;
}
