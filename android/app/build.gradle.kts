plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.zmlsaggg.nyx"
    compileSdk = 35
    defaultConfig {
        applicationId = "com.zmlsaggg.nyx"
        minSdk = 26
        targetSdk = 35
        versionCode = 1
        versionName = "0.1.0-android-preview"
    }
}
