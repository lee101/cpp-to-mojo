// new/delete, new[]/delete[], destructors in C++ scope order, RAII, copy constructor
#include <cstdio>

struct Tracer {
    int id;
    Tracer(int i) : id(i) { printf("ctor %d\n", id); }
    ~Tracer() { printf("dtor %d\n", id); }
    void hello() const { printf("hello %d\n", id); }
};

struct Buffer {
    int* data;
    int size;
    Buffer(int n) : data(new int[n]), size(n) {
        for (int i = 0; i < n; i++) data[i] = i * 10;
    }
    Buffer(const Buffer& o) : data(new int[o.size]), size(o.size) {
        for (int i = 0; i < size; i++) data[i] = o.data[i];
        printf("copied %d\n", size);
    }
    ~Buffer() { delete[] data; }
    int sum() const { int s = 0; for (int i = 0; i < size; i++) s += data[i]; return s; }
};

struct Node {
    int value;
    Node* next;
    Node(int v, Node* n) : value(v), next(n) {}
};

int use_tracers(int n) {
    Tracer a(1);
    if (n > 0) {
        Tracer b(2);
        b.hello();
        if (n > 5) return 5;
    }
    Tracer c(3);
    for (int i = 0; i < 2; i++) {
        Tracer loop(10 + i);
    }
    return n;
}

int main() {
    printf("r=%d\n", use_tracers(1));
    printf("r=%d\n", use_tracers(7));
    Tracer* t = new Tracer(42);
    t->hello();
    delete t;
    Buffer b(5);
    Buffer c = b;
    c.data[0] = 100;
    printf("sums %d %d\n", b.sum(), c.sum());
    Node* head = nullptr;
    for (int i = 0; i < 5; i++) head = new Node(i, head);
    int total = 0;
    while (head) {
        Node* nx = head->next;
        total += head->value;
        delete head;
        head = nx;
    }
    printf("total %d\n", total);
    double* arr = new double[3];
    arr[0] = 1.5; arr[1] = 2.5; arr[2] = 3.0;
    printf("%.1f\n", arr[0] + arr[1] + arr[2]);
    delete[] arr;
    Tracer* ts = new Tracer[2]{Tracer(7), Tracer(8)};
    delete[] ts;
    return 0;
}
