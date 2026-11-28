// Driver for delaunator-cpp (https://github.com/delfrrr/delaunator-cpp, MIT): triangulates a
// deterministic pseudo-random point set and prints the triangulation summary.
#include <cstdio>
#include <vector>
#include "delaunator.hpp"

static unsigned int lcg_state = 12345u;
static double next_rand() {
    lcg_state = lcg_state * 1103515245u + 12345u;
    return (double)((lcg_state >> 8) & 0xFFFF) / 65536.0;
}

int main() {
    std::vector<double> coords;
    for (int i = 0; i < 200; i++) {
        coords.push_back(next_rand() * 100.0);
        coords.push_back(next_rand() * 100.0);
    }
    delaunator::Delaunator d(coords);
    printf("triangles %zu halfedges %zu\n", d.triangles.size() / 3, d.halfedges.size());
    printf("hull area %.6f\n", d.get_hull_area());
    unsigned long checksum = 0;
    for (size_t i = 0; i < d.triangles.size(); i++) checksum = checksum * 31 + d.triangles[i];
    printf("checksum %lu\n", checksum);
    for (size_t i = 0; i < 5 * 3; i += 3) {
        printf("tri %zu: %zu %zu %zu\n", i / 3, d.triangles[i], d.triangles[i + 1], d.triangles[i + 2]);
    }
    size_t unpaired = 0;
    for (size_t i = 0; i < d.halfedges.size(); i++) if (d.halfedges[i] == delaunator::INVALID_INDEX) unpaired++;
    printf("hull edges %zu\n", unpaired);
    // a degenerate input: all points collinear -> exception
    std::vector<double> line;
    for (int i = 0; i < 5; i++) { line.push_back(i); line.push_back(2 * i); }
    try {
        delaunator::Delaunator bad(line);
        printf("unexpected\n");
    } catch (const std::runtime_error& e) {
        printf("caught: %s\n", e.what());
    }
    return 0;
}
