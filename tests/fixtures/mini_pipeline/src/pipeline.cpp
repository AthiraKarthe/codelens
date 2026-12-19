#include "stages.h"
#include <cstdio>
#include <cstdlib>
#include <memory>
#include <mutex>

namespace cvlite {

class Pipeline {
public:
    void add(std::unique_ptr<Stage> s) { stages_.push_back(std::move(s)); }

    // Runs every stage in order. Returns an empty image if loading failed.
    Image run(const std::string& path) {
        std::lock_guard<std::mutex> guard(mu_);
        ImageLoader loader;
        Image img = loader.load(path);
        if (img.empty()) return img;
        for (auto& s : stages_) {
            img = s->apply(img);
        }
        return img;
    }

private:
    std::vector<std::unique_ptr<Stage>> stages_;
    std::mutex mu_;
};

}  // namespace cvlite

extern "C" int run_default(const char* path) {
    cvlite::Pipeline p;
    p.add(std::make_unique<cvlite::Resize>(64, 64));
#ifdef WITH_BLUR
    p.add(std::make_unique<cvlite::Blur>(1));
#endif
    cvlite::Image out = p.run(path);
    if (out.empty()) {
        std::fprintf(stderr, "pipeline failed\n");
        return 1;
    }
    return 0;
}

int main(int argc, char** argv) {
    const char* path = argc > 1 ? argv[1] : std::getenv("CVLITE_INPUT");
    return run_default(path);
}
