#include "stages.h"
#include <algorithm>

namespace cvlite {

namespace {
// Nearest-neighbour sample; internal helper.
unsigned char sample(const Image& in, int x, int y) {
    x = clamp(x, 0, in.width - 1);
    y = clamp(y, 0, in.height - 1);
    return in.pixels[y * in.width + x];
}
}  // namespace

Image Resize::apply(const Image& in) {
    Image out;
    out.width = w_;
    out.height = h_;
    out.pixels.resize(w_ * h_);
    for (int y = 0; y < h_; ++y)
        for (int x = 0; x < w_; ++x)
            out.pixels[y * w_ + x] = sample(in, x * in.width / w_, y * in.height / h_);
    return out;
}

Image Blur::apply(const Image& in) {
    if (k_ <= 0) {
        throw std::invalid_argument("kernel must be positive");
    }
    Image out = in;
    auto avg = [&](int x, int y) {
        int s = 0;
        for (int dy = -k_; dy <= k_; ++dy)
            for (int dx = -k_; dx <= k_; ++dx)
                s += sample(in, x + dx, y + dy);
        return s / ((2 * k_ + 1) * (2 * k_ + 1));
    };
    for (int y = 0; y < in.height; ++y)
        for (int x = 0; x < in.width; ++x)
            out.pixels[y * in.width + x] = static_cast<unsigned char>(avg(x, y));
    return out;
}

}  // namespace cvlite
