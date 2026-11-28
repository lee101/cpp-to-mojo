// std::vector, std::string, std::array, std::pair, std::unique_ptr, algorithms, iostream
#include <algorithm>
#include <array>
#include <iostream>
#include <memory>
#include <string>
#include <utility>
#include <vector>

struct Item {
    std::string name;
    int qty;
    Item(const std::string& n, int q) : name(n), qty(q) {}
};

int sum(const std::vector<int>& v) {
    int s = 0;
    for (int x : v) s += x;
    return s;
}

std::string repeat(const std::string& s, int n) {
    std::string out;
    for (int i = 0; i < n; i++) out += s;
    return out;
}

int main() {
    std::vector<int> v;
    for (int i = 0; i < 10; i++) v.push_back((i * 7) % 10);
    std::cout << "size " << v.size() << " sum " << sum(v) << std::endl;
    std::sort(v.begin(), v.end());
    for (size_t i = 0; i < v.size(); i++) std::cout << v[i] << " ";
    std::cout << "\n";
    for (auto& x : v) x *= 2;
    v.pop_back();
    std::cout << v.front() << " " << v.back() << " " << v.empty() << std::endl;
    std::vector<double> w(3, 1.5);
    w[1] = 4.0;
    double t = 0;
    for (double d : w) t += d;
    std::cout << "w " << t << "\n";
    std::vector<int> init = {4, 8, 15, 16, 23, 42};
    std::reverse(init.begin(), init.end());
    std::cout << init[0] << " " << std::max(init[1], init[2]) << " " << std::min(3, -4) << "\n";

    std::string s = "hello";
    std::string u = s + ", " + "world";
    u += '!';
    std::cout << u << " len=" << u.size() << " find=" << u.find("world") << " sub=" << u.substr(0, 4) << "\n";
    std::cout << (s == "hello") << (s < u) << " " << repeat("ab", 3) << " " << std::to_string(42) << "\n";
    std::string copy = u;
    copy[0] = 'J';
    std::cout << copy << " " << u << "\n";

    std::vector<Item> items;
    items.push_back(Item("apple", 3));
    items.push_back(Item("pear", 5));
    int q = 0;
    for (const auto& it : items) { q += it.qty; std::cout << it.name << ":" << it.qty << " "; }
    std::cout << q << "\n";

    std::array<int, 4> arr = {1, 2, 3, 4};
    int prod = 1;
    for (int a : arr) prod *= a;
    std::cout << "prod " << prod << " " << arr.size() << "\n";

    std::pair<int, std::string> pr = std::make_pair(7, std::string("seven"));
    std::cout << pr.first << "=" << pr.second << "\n";

    std::unique_ptr<Item> up(new Item("box", 1));
    up->qty += 9;
    std::cout << up->name << " " << up->qty << " " << (*up).qty << "\n";
    std::unique_ptr<int> ip = std::make_unique<int>(5);
    *ip += 1;
    std::cout << *ip << std::endl;
    return 0;
}
