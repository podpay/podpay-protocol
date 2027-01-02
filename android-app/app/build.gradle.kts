plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "id.podpay.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "id.podpay.app"
        minSdk = 24
        targetSdk = 35
        versionCode = 3
        versionName = "2.0.0"
    }

    buildFeatures {
        buildConfig = true
    }

    // 3 APK Terpisah yang bisa di-install bersamaan di 1 HP Android!
    flavorDimensions += "role"
    productFlavors {
        create("customer") {
            dimension = "role"
            applicationId = "id.podpay.customer"
            resValue("string", "app_name", "PODPAY")
            resValue("string", "splash_subtitle", "Pesan Makanan &amp; Dompet \$POD")
            buildConfigField("String", "APP_ROLE", "\"customer\"")
            buildConfigField("String", "START_URL", "\"https://podpay.id/customer\"")
        }
        create("merchant") {
            dimension = "role"
            applicationId = "id.podpay.merchant"
            resValue("string", "app_name", "PODPAY Warung")
            resValue("string", "splash_subtitle", "Kelola Order &amp; Menu · 0% Komisi")
            buildConfigField("String", "APP_ROLE", "\"merchant\"")
            buildConfigField("String", "START_URL", "\"https://podpay.id/merchant\"")
        }
        create("courier") {
            dimension = "role"
            applicationId = "id.podpay.courier"
            resValue("string", "app_name", "PODPAY Kurir")
            resValue("string", "splash_subtitle", "Bursa Antaran · 100% Ongkir Utuh")
            buildConfigField("String", "APP_ROLE", "\"courier\"")
            buildConfigField("String", "START_URL", "\"https://podpay.id/courier\"")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("androidx.swiperefreshlayout:swiperefreshlayout:1.1.0")
    implementation("androidx.webkit:webkit:1.12.1")
}
