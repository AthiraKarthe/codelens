#include <gtest/gtest.h>
#include "stages.h"

namespace cvlite {

class LoaderTest : public ::testing::Test {
protected:
    Image LoadFixture() { return loader_.load("fixture.raw"); }
    ImageLoader loader_;
};

TEST_F(LoaderTest, LoadsFixture) {
    Image img = LoadFixture();
    ASSERT_FALSE(img.empty());
}

TEST(StagesTest, BlurRejectsZeroKernel) {
    Blur b(0);
    EXPECT_THROW(b.apply(Image{}), std::invalid_argument);
}

}  // namespace cvlite
