#pragma once
#include "image.h"

namespace cvlite {

class Stage {
public:
    virtual ~Stage() = default;
    virtual Image apply(const Image& in) = 0;
};

class Resize : public Stage {
public:
    Resize(int w, int h) : w_(w), h_(h) {}
    Image apply(const Image& in) override;
private:
    int w_, h_;
};

class Blur : public Stage {
public:
    explicit Blur(int k) : k_(k) {}
    Image apply(const Image& in) override;
private:
    int k_;
};

template <typename T>
T clamp(T v, T lo, T hi) { return v < lo ? lo : (v > hi ? hi : v); }

}  // namespace cvlite
