import setuptools

setuptools.setup(
    name="zonzaio",
    version="0.0.1",
    description="based on bobo",
    author="mrsipan",
    py_modules=["zonzaio"],
    package_dir={"": "."},
    install_requires=[
        "starlette",
        ],
    python_requires=">=3.8",
    )
